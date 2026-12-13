#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock || true
cd "$HOME/Iuperbot"
mkdir -p data
python main.py >> data/runtime.log 2>&1
