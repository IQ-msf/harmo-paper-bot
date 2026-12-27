"""Start file for the server: runs the paper-trading bot."""
import runpy
import sys
from pathlib import Path

paper = Path(__file__).resolve().parent / "paper"
sys.path.insert(0, str(paper))
runpy.run_path(str(paper / "paper_bot.py"), run_name="__main__")
