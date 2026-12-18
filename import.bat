setlocal
cd scratch
if exist home.sqlite del home.sqlite
if exist home.sqlite-wal del home.sqlite-wal
if exist home.sqlite-shm del home.sqlite-shm
..\.venv\Scripts\python -m household_finance.qif import ../home-data/HOME.qif --db home.sqlite
