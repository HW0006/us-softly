# Make Us, softly available to other couples

The app uses one public Vercel URL for everyone. Each couple creates a separate
space and chooses a passphrase for that space. The partner invite link contains
only the room ID; it never contains the passphrase. Both partners enter the
same passphrase to access their shared notes.

## Vercel setup

1. Import `HW0006/us-softly` from GitHub into Vercel. Leave the root directory
   as `./`; this project does not need a build command or output directory.
   Vercel's Python runtime detects the WSGI `app` exposed by `server.py`.
2. In the Vercel project, open **Infrastructure → Storage → Create Database**.
   Choose **Upstash Redis** and connect it to this project. Confirm the project
   has `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` for Production.
   The Marketplace integration normally adds these automatically.
3. Deploy Production. There is no global `US_PASSCODE`; each couple chooses
   its own passphrase inside the app.

## Using the links

- Share the app's main Production URL with any couple. They choose **Create our
  space**, then set a passphrase of at least 12 characters.
- The app creates a unique invite URL for their partner. They share that link
  and tell their partner the passphrase separately.
- In **About us**, **Copy app link** copies the general link for other couples;
  **Copy partner link** copies the current couple's private invite URL.

The Redis key for each space is derived from a random room ID. Room passphrases
are stored only as salted PBKDF2 hashes; devices receive temporary session
tokens after a successful unlock. Existing browser-only notes are carried into
the first space created from that browser.
