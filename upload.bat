@echo off
TITLE Upload Repository Changes
echo Adding and committing changes...
git add .
git commit -m "Rework into Tape_Archiver_suite_v0.1"
echo Pushing to remote repository...
git push
pause
