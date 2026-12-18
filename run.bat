setlocal
cd home-data
if %errorlevel%==0 ..\.venv\Scripts\python -m household_finance.web --db home.sqlite