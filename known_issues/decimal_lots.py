"""A non-integer price movement remains representable in a paper order."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hedgebook.archive import Store
from hedgebook.domain import ContractTape, DayTape, Quote
from hedgebook.fixtures import band_snapshot


def order(root, label, movement):
    day = DayTape(label, "本地合成对冲样例", 0, 2, {
        "X": ContractTape("X", [Quote("X", label, 0, 10, 1, 1), Quote("X", label, 2, 11, 1, 3)]),
        "Y": ContractTape("Y", [Quote("Y", label, 0, 20, 1, 2),
                               Quote("Y", label, 2, 20 + movement, 1, 4)]),
    })
    Store(root).save_band(label, 1, band_snapshot(day, 1))

    def cli(*args):
        return subprocess.run([sys.executable, "-B", "-m", "hedgebook.cli", *args, "--root", str(root)],
                              cwd=ROOT, capture_output=True, text=True)
    result = cli("research", "publish", "--day", label, "--rev", "1")
    assert result.returncode == 0, result.stderr
    init = cli("seat", "init", "--template", "custom", "--id", "paper", "--exposure", "2",
               "--bids", '[{"price":21,"size":6}]', "--asks", "[]")
    assert init.returncode == 0, init.stderr
    return cli("hedge", "order", "--seat", "paper", "--day", label, "--rev", "1", "--source", "table")


def check():
    with TemporaryDirectory() as work:
        path = Path(work)
        control = order(path / "whole", "WHOLE", 1)
        assert control.returncode == 0, control.stderr
        print("Control: integer movement produces a valid paper order.", flush=True)
        fractional = order(path / "decimal", "DECIMAL", 0.5)
        assert fractional.returncode == 0, "D1_FRACTION: legal half-price movement lost its paper order"


if __name__ == "__main__":
    check()
