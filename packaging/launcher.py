"""Entry point of QuickTalk.exe (PyInstaller starts this file)."""

import multiprocessing

from quicktalk.__main__ import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
