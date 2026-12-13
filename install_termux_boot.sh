#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
mkdir -p "$HOME/.termux/boot"
cp termux_boot/start-iuperbot.sh "$HOME/.termux/boot/start-iuperbot"
chmod +x "$HOME/.termux/boot/start-iuperbot"
echo "Termux:Boot script installed. Install/open Termux:Boot once, then restart the device to test."
