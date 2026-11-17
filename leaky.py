"""Demo memory leak: grows RAM use at a steady rate, then holds it.

It stops growing when system memory reaches --target percent (or --max-mb),
so the demo is repeatable and never crashes the laptop. Close it with Ctrl+C
or let DEX Pulse end it.

    python leaky.py                 # grow ~100 MB/s until RAM reaches 93%
    python leaky.py --target 91 --rate 200
"""
import argparse
import time

import psutil


def main() -> None:
    parser = argparse.ArgumentParser(description="DEX Pulse demo memory leak")
    parser.add_argument("--rate", type=int, default=100, help="MB to allocate per second")
    parser.add_argument("--target", type=float, default=93.0, help="stop growing at this system RAM %%")
    parser.add_argument("--max-mb", type=int, default=16000, help="never hold more than this many MB")
    args = parser.parse_args()

    chunks: list[bytearray] = []
    held_mb = 0
    print(f"leaky.py: growing {args.rate} MB/s until RAM {args.target}% (max {args.max_mb} MB)")
    try:
        while True:
            ram = psutil.virtual_memory().percent
            if ram < args.target and held_mb < args.max_mb:
                step = min(args.rate, args.max_mb - held_mb)
                # filled (not zeroed) so the OS really commits the memory
                chunks.append(bytearray(b"\x01") * (step * 1024 * 1024))
                held_mb += step
                print(f"  holding {held_mb} MB, system RAM {psutil.virtual_memory().percent:.1f}%")
            time.sleep(1)
    except KeyboardInterrupt:
        print("leaky.py: stopped, memory released")


if __name__ == "__main__":
    main()
