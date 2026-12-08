@echo off
cd /d "%~dp0.."
"server\.venv\Scripts\python.exe" live_test\api_inventory.py > live_test\inventory_console.txt 2>&1
