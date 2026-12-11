@echo off
rem Double-click to start Jarvis, or: jarvis.cmd [start|stop|restart|status|logs]
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0jarvis.ps1" %*
