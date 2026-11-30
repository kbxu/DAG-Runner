@echo off
rem Copy this file to var\stop-satellite.bat and adjust DAGR_PYTHON to the target interpreter.
rem Requests the satellite watchdog to gracefully stop the agent and exit.
setlocal
if not defined DAGR_PYTHON set "DAGR_PYTHON=python.exe"
pushd "%~dp0.."
set "ROOT=%CD%"
"%DAGR_PYTHON%" -m dagrunner.watchdog --stop --role satellite --root "%ROOT%"
if errorlevel 1 pause
goto :eof
