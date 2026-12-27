"""Offline runner for the subset of Lipi v2 used by harmonic_trading.lipi.

It translates the real .lipi file to Python and runs it bar by bar, so the tests exercise
the shipped logic rather than a second copy of it. It is NOT GoCharting's compiler: passing
here does not prove the script compiles or behaves identically on the platform.
"""
import math
import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "gocharting" / "harmonic_trading.lipi"
NA = float("nan")


class LipiError(Exception):
    pass


# --------------------------------------------------------------------------- translator
TOKEN = re.compile(r"""\s*(?:(?P<num>\d+\.\d*|\.\d+|\d+)|(?P<str>"[^"]*"|'[^']*')|(?P<col>\#[0-9A-Fa-f]{6,8})
    |(?P<name>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)|(?P<op>\?|:=|\+=|-=|==|!=|<=|>=|=>|[-+*/%<>=(),\[\]:.{}]))""", re.X)
SERIES = {"open", "high", "low", "close", "time", "volume"}
BUILTIN = {"bar_index", "last_bar_index", "na", "nz", "int", "float", "alert", "alertcondition", "plotshape",
           "indicator", "true", "false"} | SERIES
NAMESPACES = {"math", "talib", "color", "array", "str", "input", "line", "label", "box", "table", "barstate",
              "syminfo", "interval", "size", "shape", "location", "position"}
BASE_TYPES = {"float", "int", "bool", "string", "color", "line", "label", "box", "table"}


def tokenize(text):
    text = re.sub(r"array\.new<\w+>", "array.new", text)
    text = re.sub(r"\barray<\w+>", "array", text)
    out, pos = [], 0
    text = text.rstrip()
    while pos < len(text):
        m = TOKEN.match(text, pos)
        if not m:
            raise LipiError(f"bad token: {text[pos:]!r}")
        out.append((m.lastgroup, m.group(m.lastgroup)))
        pos = m.end()
    return out


def strip_comment(line):
    quote = None
    for i, ch in enumerate(line):
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif line[i:i + 2] == "//":
            return line[:i]
    return line


class Translator:
    def __init__(self, source):
        self.lines = [(n, strip_comment(l).strip()) for n, l in enumerate(source.splitlines(), 1)]
        self.lines = [(n, l) for n, l in self.lines if l]
        self.out = []
        self.scopes = [{}]
        self.types = set()
        self.functions = set()
        self.builtins_used = set()
        self.in_func = None
        self.line_no = 0

    def err(self, msg):
        raise LipiError(f"line {self.line_no}: {msg}")

    # -- expressions
    def parse(self, toks):
        self.toks, self.i = toks, 0
        code = self.ternary()
        if self.i != len(self.toks):
            self.err(f"unexpected {self.toks[self.i][1]!r}")
        return code

    def peek(self):
        return self.toks[self.i][1] if self.i < len(self.toks) else None

    def take(self, expected=None):
        if self.i >= len(self.toks):
            self.err("unexpected end of line")
        tok = self.toks[self.i]
        if expected and tok[1] != expected:
            self.err(f"expected {expected!r}, got {tok[1]!r}")
        self.i += 1
        return tok

    def ternary(self):
        cond = self.or_()
        if self.peek() == "?":
            self.take()
            a = self.ternary()
            self.take(":")
            b = self.ternary()
            return f"(({a}) if truth({cond}) else ({b}))"
        return cond

    def or_(self):
        left = self.and_()
        while self.peek() == "or":
            self.take()
            left = f"OR({left}, {self.and_()})"
        return left

    def and_(self):
        left = self.compare()
        while self.peek() == "and":
            self.take()
            left = f"AND({left}, {self.compare()})"
        return left

    def compare(self):
        left = self.add()
        if self.peek() in ("==", "!=", "<", ">", "<=", ">="):
            op = self.take()[1]
            left = f"({left} {op} {self.add()})"
            if self.peek() in ("==", "!=", "<", ">", "<=", ">="):
                self.err("comparisons do not chain")
        return left

    def add(self):
        left = self.mul()
        while self.peek() in ("+", "-"):
            op = self.take()[1]
            left = f"({left} {op} {self.mul()})"
        return left

    def mul(self):
        left = self.unary()
        while self.peek() in ("*", "/", "%"):
            op = self.take()[1]
            right = self.unary()
            left = f"DIV({left}, {right})" if op == "/" else f"({left} {op} {right})"
        return left

    def unary(self):
        if self.peek() == "-":
            self.take()
            return f"(-{self.unary()})"
        if self.peek() == "not":
            self.take()
            return f"NOT({self.unary()})"
        return self.primary()

    def args(self):
        self.take("(")
        out = []
        while self.peek() != ")":
            if self.i + 1 < len(self.toks) and self.toks[self.i][0] == "name" and self.toks[self.i + 1][1] == "=":
                key = self.take()[1]
                self.take("=")
                out.append(f"{key}={self.ternary()}")
            else:
                out.append(self.ternary())
            if self.peek() == ",":
                self.take()
        self.take(")")
        return ", ".join(out)

    def lookup(self, name):
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def primary(self):
        kind, value = self.take()
        if kind == "num":
            return value
        if kind in ("str", "col"):
            return value if kind == "str" else repr(value)
        if value == "(":
            inner = self.ternary()
            self.take(")")
            return f"({inner})"
        if kind != "name":
            self.err(f"unexpected {value!r}")
        head, *rest = value.split(".")
        if self.lookup(head) is not None:
            code = ".".join([f"v_{head}", *rest])
        elif head in self.types and rest == ["new"]:
            return f"T_{head}({self.args()})"
        elif head in NAMESPACES and (rest or head in ("int", "float")):
            self.builtins_used.add(value)
            code = f"L_{head}." + ".".join(rest)
        elif head in self.functions:
            return f"F_{head}({self.args()})"
        elif head == "na":
            if self.peek() == "(":
                return f"is_na({self.args()})"
            return "NA"
        elif head in ("true", "false"):
            return head.capitalize()
        elif head in SERIES:
            if self.peek() == "[":
                self.take()
                index = self.ternary()
                self.take("]")
                return f"S_{head}[{index}]"
            return f"S_{head}[0]"
        elif head in BUILTIN:
            self.builtins_used.add(value)
            code = f"B_{head}" if head not in ("bar_index", "last_bar_index") else f"G_{head}[0]"
        else:
            self.err(f"undeclared name {value!r}")
        while self.peek() in ("(", "[", "."):
            if self.peek() == "(":
                code += f"({self.args()})"
            elif self.peek() == ".":
                self.take()
                code += "." + self.take()[1]
            else:
                self.err("history is only supported on price series")
        return code

    # -- statements
    def declare(self, name, is_static):
        if name in self.scopes[-1]:
            self.err(f"{name!r} is already defined in this scope")
        if name in BUILTIN:
            self.err(f"{name!r} is a built-in name")
        self.scopes[-1][name] = {"static": is_static, "depth": len(self.scopes)}

    def emit(self, depth, code):
        self.out.append("    " * depth + code)

    def translate(self):
        pos = self.block(0, 0, top=True)
        if pos != len(self.lines):
            self.err("unbalanced braces")
        return "\n".join(self.out)

    def block(self, pos, depth, top=False):
        start = len(self.out)
        while pos < len(self.lines):
            self.line_no, line = self.lines[pos]
            if line.startswith("}"):
                if top:
                    self.err("unmatched }")
                break
            pos = self.statement(pos, depth, line)
        if len(self.out) == start:
            self.emit(depth, "pass")
        return pos

    def body(self, pos, depth, names=()):
        self.scopes.append({})
        for n in names:
            self.declare(n, False)
        pos = self.block(pos, depth)
        self.scopes.pop()
        if pos >= len(self.lines):
            self.err("missing }")
        return pos

    def statement(self, pos, depth, line):
        toks = tokenize(line)
        first = toks[0][1]
        if first == "indicator":
            return pos + 1
        if first == "type":
            name, fields, pos = toks[1][1], [], pos + 1
            while self.lines[pos][1] != "}":
                fields.append(tuple(self.lines[pos][1].split()))
                pos += 1
            self.types.add(name)
            self.emit(depth, f"T_{name} = make_type({name!r}, {fields!r})")
            return pos + 1
        if first == "func":
            return self.function(pos, depth, toks)
        if first == "if":
            return self.if_chain(pos, depth, toks[1:-1])
        if first == "while":
            self.emit(depth, f"while truth({self.parse(toks[1:-1])}):")
            return self.body(pos + 1, depth + 1) + 1
        if first == "for":
            if toks[2][1] != "in":
                self.err("only for-in loops are supported")
            var = toks[1][1]
            seq = self.parse(toks[3:-1])
            self.emit(depth, f"for v_{var} in list({seq}):")
            return self.body(pos + 1, depth + 1, [var]) + 1
        if first in ("continue", "break"):
            self.emit(depth, first)
            return pos + 1
        if first == "return":
            self.emit(depth, f"return {self.parse(toks[1:])}")
            return pos + 1
        self.simple(depth, toks)
        return pos + 1

    def simple(self, depth, toks):
        is_static = toks[0][1] == "static"
        if is_static:
            toks = toks[1:]
        eq = next((i for i, t in enumerate(toks) if t[1] in ("=", ":=", "+=", "-=") and self.level(toks, i) == 0), None)
        if eq is None:
            self.emit(depth, self.parse(toks))
            return
        lhs, op, rhs = toks[:eq], toks[eq][1], toks[eq + 1:]
        value = self.parse(rhs)
        if op == "=":
            name = lhs[-1][1]
            if len(lhs) == 2:
                if lhs[0][1] not in BASE_TYPES | self.types | {"array"}:
                    self.err(f"unknown type {lhs[0][1]!r}")
            self.declare(name, is_static)
            if is_static:
                self.emit(depth, f"if 'v_{name}' not in globals():")
                self.emit(depth + 1, f"v_{name} = {value}")
            else:
                self.emit(depth, f"v_{name} = {value}")
            return
        target = "".join(t[1] for t in lhs)
        head, *rest = target.split(".")
        info = self.lookup(head)
        if info is None:
            self.err(f"assignment to undeclared name {head!r}")
        if self.in_func and not rest and info["depth"] <= self.in_func:
            self.err(f"cannot modify global variable {head!r} in function")
        code = ".".join([f"v_{head}", *rest])
        self.emit(depth, f"{code} {'=' if op == ':=' else op} {value}")

    @staticmethod
    def level(toks, i):
        return sum({"(": 1, ")": -1, "[": 1, "]": -1}.get(t[1], 0) for t in toks[:i])

    def function(self, pos, depth, toks):
        name = toks[1][1]
        close = next(i for i, t in enumerate(toks) if t[1] == ")")
        inner = toks[3:close]
        params, group = [], []
        for t in inner + [("op", ",")]:
            if t[1] == ",":
                if group:
                    params.append(group[-1][1])
                group = []
            else:
                group.append(t)
        self.emit(depth, f"def F_{name}({', '.join('v_' + p for p in params)}):")
        previous = self.in_func
        self.in_func = len(self.scopes)
        rest = toks[close + 1:]
        if rest[0][1] == "=>":
            self.scopes.append({})
            for p in params:
                self.declare(p, False)
            self.emit(depth + 1, f"return {self.parse(rest[1:])}")
            self.scopes.pop()
            end = pos + 1
        else:
            end = self.body(pos + 1, depth + 1, params) + 1
        self.in_func = previous
        self.functions.add(name)
        return end

    def if_chain(self, pos, depth, cond):
        self.emit(depth, f"if truth({self.parse(cond)}):")
        pos = self.body(pos + 1, depth + 1)
        while True:
            self.line_no, line = self.lines[pos]
            toks = tokenize(line)
            if line == "}":
                return pos + 1
            if toks[1][1] != "else":
                self.err("expected else")
            if len(toks) > 3 and toks[2][1] == "if":
                self.emit(depth, f"elif truth({self.parse(toks[3:-1])}):")
            else:
                self.emit(depth, "else:")
            pos = self.body(pos + 1, depth + 1)


# --------------------------------------------------------------------------- runtime
def is_na(x):
    return x is None or (isinstance(x, float) and math.isnan(x))


def truth(x):
    return False if is_na(x) else bool(x)


def AND(a, b):
    return truth(a) and truth(b)


def OR(a, b):
    return truth(a) or truth(b)


def NOT(a):
    return not truth(a)


def DIV(a, b):
    return NA if b == 0 else a / b


def make_type(name, fields):
    names = [f[1] for f in fields]
    defaults = {f[1]: (False if f[0] == "bool" else NA) for f in fields}

    class Record:
        __slots__ = names

        def __init__(self, *args, **kw):
            values = dict(defaults)
            values.update(zip(names, args))
            values.update(kw)
            for key, val in values.items():
                setattr(self, key, val)

    Record.__name__ = name
    return Record


class NS:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def __getattr__(self, item):
        return item


class Series:
    def __init__(self, values, clock):
        self.values, self.clock = values, clock

    def __getitem__(self, back):
        back = int(back)
        if back < 0 or back > 500:
            raise LipiError(f"history index {back} outside 0..500")
        i = self.clock[0] - back
        return self.values[i] if i >= 0 else NA


def _tostring(v, fmt=None, mintick=None):
    if is_na(v):
        return "NaN"
    places = len(fmt.split(".")[1]) if fmt and "." in fmt else (0 if fmt == "#" else 4)
    text = f"{v:.{places}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _nan_guard(fn):
    return lambda *a: NA if any(is_na(x) for x in a) else fn(a)


def _get(a, i):
    if not 0 <= i < len(a):
        raise LipiError(f"index out of bounds: {i}, length {len(a)}")
    return a[i]


def _set(a, i, v):
    _get(a, i)
    a[i] = v


class Run:
    def __init__(self, bars, inputs=None, last_bar_confirmed=True, symbol="SIM:SPOT:TEST", tf="15m"):
        self.bars = bars
        self.alerts = []
        self.marks = {}
        self.drawn = {}
        self.cells = {}
        self.inputs = inputs or {}
        self._run(last_bar_confirmed, symbol, tf)

    def _input(self, default, title="", **kw):
        return self.inputs.get(title, default)

    def _talib(self):
        state = {}

        def atr(length):
            i = self.clock[0]
            h, l = self.bars[i][1], self.bars[i][2]
            tr = h - l if i == 0 else max(h - l, abs(h - self.bars[i - 1][3]), abs(l - self.bars[i - 1][3]))
            s = state.setdefault("atr", [[], None])
            if s[1] is None:
                s[0].append(tr)
                if len(s[0]) == length:
                    s[1] = sum(s[0]) / length
            else:
                s[1] = (s[1] * (length - 1) + tr) / length
            return NA if s[1] is None else s[1]

        def rsi(src, length):
            s = state.setdefault("rsi", {"prev": None, "n": 0, "up": 0.0, "down": 0.0})
            if s["prev"] is None:
                s["prev"] = src
                return NA
            change, s["prev"] = src - s["prev"], src
            up, down = max(change, 0.0), max(-change, 0.0)
            s["n"] += 1
            if s["n"] <= length:
                s["up"] += up / length
                s["down"] += down / length
                if s["n"] < length:
                    return NA
            else:
                s["up"] = (s["up"] * (length - 1) + up) / length
                s["down"] = (s["down"] * (length - 1) + down) / length
            if s["down"] == 0:
                return 100.0
            return 100.0 - 100.0 / (1.0 + s["up"] / s["down"])

        return NS(atr=atr, rsi=rsi)

    def _run(self, last_confirmed, symbol, tf):
        translator = Translator(SCRIPT.read_text(encoding="utf-8"))
        code = compile(translator.translate(), "harmonic_trading.lipi", "exec")
        self.builtins_used = translator.builtins_used
        self.clock = [0]
        n = len(self.bars)
        barstate = NS(isconfirmed=True, islast=False, isrealtime=False, ishistory=True)
        counter = {"id": 0}

        def drawing(kind):
            store = self.drawn.setdefault(kind, {})

            def new(*args, **kw):
                counter["id"] += 1
                store[counter["id"]] = (args, kw)
                return counter["id"]

            return NS(new=new, delete=lambda h: store.pop(h, None))

        def cell(t, col, row, text="", **kw):
            self.cells[(col, row)] = text

        def plotshape(value, title="", **kw):
            if truth(value):
                self.marks.setdefault(title, []).append(self.clock[0])

        env = {
            "NA": NA, "is_na": is_na, "truth": truth, "AND": AND, "OR": OR, "NOT": NOT, "DIV": DIV,
            "make_type": make_type,
            "S_time": Series([b[4] for b in self.bars], self.clock),
            "S_open": Series([b[0] for b in self.bars], self.clock),
            "S_high": Series([b[1] for b in self.bars], self.clock),
            "S_low": Series([b[2] for b in self.bars], self.clock),
            "S_close": Series([b[3] for b in self.bars], self.clock),
            "G_bar_index": self.clock, "G_last_bar_index": [n - 1],
            "B_nz": lambda x, y=0: y if is_na(x) else x,
            "B_alert": lambda msg: self.alerts.append((self.clock[0], msg)),
            "B_alertcondition": lambda *a, **k: None,
            "B_plotshape": plotshape,
            "L_input": NS(int=self._input, float=self._input, bool=self._input, string=self._input),
            "L_math": NS(abs=abs, min=_nan_guard(min), max=_nan_guard(max), floor=math.floor),
            "L_talib": self._talib(),
            "L_str": NS(tostring=_tostring),
            "L_array": NS(new=lambda size=0: [], push=list.append, get=_get, set=_set, length=len,
                          shift=lambda a: a.pop(0), pop=list.pop, clear=list.clear, copy=list,
                          includes=lambda a, v: v in a),
            "L_line": drawing("line"), "L_label": drawing("label"), "L_box": drawing("box"),
            "L_table": NS(new=lambda *a, **k: "table", cell=cell),
            "L_color": NS(new=lambda c, a: c), "L_barstate": barstate,
            "L_syminfo": NS(ticker=symbol), "L_interval": NS(interval=tf),
            "L_size": NS(), "L_shape": NS(), "L_location": NS(), "L_position": NS(),
        }
        for i in range(n):
            self.clock[0] = i
            barstate.islast = i == n - 1
            barstate.isconfirmed = last_confirmed or i < n - 1
            barstate.isrealtime = not barstate.isconfirmed
            exec(code, env)
        self.env = env

    # -- conveniences for tests
    def events(self):
        import json
        out = []
        for bar, msg in self.alerts:
            payload = json.loads(msg)
            out.extend(dict(e, bar=bar, payload=payload) for e in payload["events"])
        return out


def check_names(index_path):
    """Every namespaced built-in used by the script must appear in the Lipi reference index."""
    translator = Translator(SCRIPT.read_text(encoding="utf-8"))
    translator.translate()
    index = Path(index_path).read_text(encoding="utf-8")
    missing = []
    for name in sorted(translator.builtins_used):
        if "." in name and not re.search(r"(?<![\w.])" + re.escape(name) + r"(?![\w])", index):
            missing.append(name)
    return missing
