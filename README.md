# gmail-mcp

Gives Claude (or any assistant that speaks MCP) all your Gmail accounts at once, plus Google Drive, Docs, Sheets and Slides.

- **Several accounts together.** Ask "did anyone answer about the lease?" and it can check work and personal.
- **Drafts first.** Sending is a separate step that has to spell out the recipients, the subject and the whole text. If any of it differs from the draft, nothing is sent, so what you approve is what goes out.
- **Replies that land right.** Follow up on an email you sent and it goes to the people you wrote to, in the same thread.
- **Yours alone.** It runs on your computer with your own Google key. Sign-ins are kept in your system's keychain. There's no server and nobody else in the middle.

**Do you need this?** If you have one Gmail account and a Claude plan, use [Claude's own Gmail connector](https://claude.ai/customize/connectors). It takes a minute. This is for several accounts, attachments, editing Docs and Sheets, or using a model other than Claude.

## Set it up

You make your own key with Google. It's free, and you do it once.

### 1. Make a Google key

Sign in to Google, then:

1. **[Create a project](https://console.cloud.google.com/projectcreate).** Call it "My mail". When it's ready, pick it at the top of the page.
2. **[Turn on the services](https://console.cloud.google.com/flows/enableapi?apiid=gmail.googleapis.com,drive.googleapis.com,sheets.googleapis.com,docs.googleapis.com,slides.googleapis.com).** This link selects all five for you.
3. **Say who it's for.** Pick one:

   | | Only the account you're signed in with | Several accounts |
   |---|---|---|
   | Go to | **[Personal mode](https://console.cloud.google.com/auth/overview/personal)** | **[Get started](https://console.cloud.google.com/auth/overview)**, name it "My mail", choose **External** |
   | Then | Nothing else | Open **[Audience](https://console.cloud.google.com/auth/audience)** and click **Publish app**. Skip this and Google signs you out every 7 days |
   | Google's "not verified" warning | No | Yes, once per account |

   Personal mode can't be changed later, so choose the right-hand column if you might add a second account.
4. **[Make the key](https://console.cloud.google.com/auth/clients).** Click **Create client**, choose **Desktop app**, then **Create**. Click **Download JSON** before you close that box.

"Publish" sounds bigger than it is. The app isn't listed anywhere, and [Google doesn't require a review](https://support.google.com/cloud/answer/13464323) for an app used by fewer than 100 people.

### 2. Install it

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). Then, with the file you downloaded:

```bash
uv tool install git+https://github.com/taher-lokhand21/gmail-mcp
gmail-mcp setup ~/Downloads/client_secret_*.json
```

It saves the key in your keychain and offers to add your first account. You can delete the downloaded file afterwards.

A browser opens so you can sign in. If you chose **External**, Google says it hasn't verified this app. The app is yours, so choose **Advanced**, then **Go to My mail (unsafe)**. Tick every box it asks about.

Add the rest whenever you like:

```bash
gmail-mcp add you@work.com
```

### 3. Tell Claude about it

Claude Code:

```bash
claude mcp add --scope user gmail-mcp -- gmail-mcp
```

Claude Desktop, Cursor and others: add this to their MCP settings, with the full path that `which gmail-mcp` prints.

```json
{ "mcpServers": { "gmail-mcp": { "command": "/Users/you/.local/bin/gmail-mcp" } } }
```

Using it with [Wazir](https://github.com/taher-lokhand21/wazir), the WhatsApp assistant? Run `./kit gmail --key FILE` and `./kit gmail --add you@gmail.com` in Wazir's folder instead; it does the steps above for you. It also gives Wazir email when it runs on OpenRouter or a local model.

## Things to ask

- *Search all my accounts for the boiler invoice and save the PDF.*
- *Draft a reply to Mary saying Thursday works, and show me before you send it.*
- *Nobody answered my email about the deposit. Follow up politely.*
- *Put last month's orders from my inbox into a new Google Sheet.*

## Staying safe

- **Emails can contain tricks.** Someone can write to you with text meant for your assistant. Email text is marked as untrusted when it's handed over, which helps and isn't a guarantee. Let your assistant ask before it sends, and read what it shows you.
- **It can do a lot.** You're granting read, send and edit access to Gmail and Drive. Add only the accounts you want it to use.
- **Two folders.** Attachments are saved to `Downloads/gmail-mcp`. Only files in `Downloads/gmail-mcp-uploads` can be attached to an email. To use others, set `GMAIL_MCP_INBOX` and `GMAIL_MCP_OUTBOX`.
- **There's a record.** Every change it makes is listed in `~/.gmail-mcp/audit.log`, without the text of your emails.
- **Trash is the limit.** It can move emails and files to the trash, where you can get them back. Unsent drafts are the exception: those it can delete.

To cut it off, run `gmail-mcp remove you@example.com`, or remove "My mail" at [myaccount.google.com/connections](https://myaccount.google.com/connections).

## If something's wrong

| You see | Do this |
|---|---|
| "Sign in again" every week | Publish the app: step 1, part 3 |
| `client_user_mismatch` | Your key is in Personal mode, which only works for the account that made it. Make a new project and choose External |
| "Sign in again" after changing your Google password | That's normal. Run `gmail-mcp add` for that account |
| "Access blocked" on a work account | Your company's Google admin has to allow the app |
| The wrong Google account keeps opening | You use several Chrome profiles. Create `~/.gmail-mcp/chrome-profiles.json` with `{"you@work.com": "Profile 2"}` |
| An API "has not been used in project" | Turn on the services: step 1, part 2 |

## Contributing

Issues and pull requests are welcome. `uv run pytest` runs the tests without an account or a network.

[MIT licensed](LICENSE). Not affiliated with Google or Anthropic.
