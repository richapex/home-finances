# Project

A Quicken Classic replacement for maintaining household finances.

## Major differences from Quicken

- Data is stored in an SQLite database. 
- Back end CRUD and logic implemented in Python.
- All data is entered by the user. No connections are made to financial institutions.- User interface is in a local browser, not a Windows or Mac UI.
  - The Browser runs on the same host as the back end. The back end web connection listens only on localhost.
- Multiple copies of the database can be run on multiple machines.
  - One is designaged as the primary installation, the others are secondary installations.
  - Reconciliation between copies will be done in this manner:
    1. Additions or changes made to entries on a secondary installation are be exported to a file.
    2. The export file is copied to the primary system. Entries in the file which have already been imported are not imported again.
    3. The file is imported on the primary installation.
    4. The entire database is copied back to the secondary system.
- Budgeting uses a budget ledger which is separate from the financial books: budget entries never affect account balances or reports of actual income and spending. Each period (monthly), a budget schedule adds an allocation entry with the expected income or spending for each category. Unspent budget carries forward. Adjustment entries change budget after the fact: moving allocations between categories, adding or removing allocations, or zeroing a category's all-time over/under budget when the category is archived. Over/under budget for any date range is actual − budgeted per category; the usual view is all-time. Budget entries are created only on the primary installation. Details are in docs/design-notes.md, section 7.