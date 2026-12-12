@echo off
setlocal
cd /d "%~dp0\src"
py -3.11 -m unittest tests.test_protocol tests.test_integration tests.test_end_to_end
pause
