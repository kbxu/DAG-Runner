@echo off
rem Copy this file to var\stop.bat and adjust DAGR_PYTHON to the target interpreter.
rem Requests the master watchdog to gracefully stop the server and exit.
setlocal
if not defined DAGR_PYTHON set "DAGR_PYTHON=python.exe"
pushd "%~dp0.."
set "ROOT=%CD%"
"%DAGR_PYTHON%" -m dagrunner.watchdog --stop --role master --root "%ROOT%"
if errorlevel 1 pause
goto :eof
