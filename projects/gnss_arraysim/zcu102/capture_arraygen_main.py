#!/usr/bin/env python3
"""Compare actual ArrayGen snapshots with the CPU model of tb_main.cc."""

from arraygen_reference import run


if __name__ == "__main__":
    run("main")
