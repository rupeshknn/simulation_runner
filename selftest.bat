@echo off
rem SimulationRunner self-test: what the task session can see (no simulation).
echo user: %USERDOMAIN%\%USERNAME%   computer: %COMPUTERNAME%   cwd: %CD%
echo --- drives
net use
echo --- tools
where tth
where inductex
where mamba
call mamba run -n gds python -c "import sys, shutil; print(sys.version.split()[0], shutil.which(\"gmsh\"))"
echo --- pause check (stdin is redirected, must not hang)
pause
echo self-test done
exit /b 0
