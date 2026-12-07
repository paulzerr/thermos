#!/usr/bin/env python3
"""Replot SQLite without another Bluetooth download."""
from config import CONFIG
from plotter import THERMOS

if __name__ == '__main__':
    print(THERMOS(CONFIG).plot()[0])
