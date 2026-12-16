# Talk Board

A custom AAC talking board: make your own tiles and boards, record your own voice, and share boards with family and therapists through Google Drive.

Live at https://d640k.github.io/talk-board/

## Tests

The tests run automatically on GitHub after every push (see the Actions tab). To run them yourself:

```
pip install playwright && python3 -m playwright install chromium
cd tests && npm install && cd ..
python3 tests/run.py              # everything
python3 tests/run.py -k drive     # only tests whose name contains "drive"
python3 tests/run.py --shots      # also save screenshots to tests/out/
```

Nothing reaches the internet during a test run. Google sign-in is blocked, Google Drive is replaced by an in-memory fake, and the symbol search and CDN libraries are served from local copies.
