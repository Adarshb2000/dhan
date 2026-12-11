# Forward your mail to Paisa

Paisa gives each user a private random address. Forward your bank, card and receipt mail to it and Paisa reads the transactions from it. The same steps, with your own address filled in, are on the **Connect email** page in the app.

Only forward financial mail. Forwarding everything also sends password resets and one-time codes to your inbox, which is not recommended.

## Gmail

1. In Gmail open Settings, then Forwarding and POP/IMAP, then Add a forwarding address. Paste your Paisa address.
2. Gmail sends a confirmation to that address. It appears at the top of your Paisa Inbox as a card with a code and a link. Click the link or copy the code into Gmail.
3. Settings, then Filters and Blocked Addresses, then Create a new filter. Paste the sender list from the Connect email page into the From box, choose Create filter, tick Forward it to and pick your Paisa address.

## Outlook

1. Settings, then Mail, then Rules, then Add new rule.
2. Condition: From, with the sender list from the Connect email page. Action: Forward to your Paisa address.

Outlook sends no confirmation mail.

## If your address leaks

On the Connect email page choose Get a new address. The old one stops working at once, so update your forwarding rule. Mail already received stays in your inbox.

## Bring in old mail

Forwarding only catches new mail. To bring in mail you already have, export it and upload it on the **Inbox**, **Import old mail** page. Each mail goes through the same reading as forwarded mail and shows up in Processing. Mail is stored sealed, like forwarded mail, and mail you already have (same Message-ID) is skipped. An imported message keeps its own date. The import can take a while and keeps going if you leave the page.

Limits: by default up to 4 GiB (`MAIL_IMPORT_MAX_BYTES`) and 100,000 messages (`MAIL_IMPORT_MAX_MESSAGES`) per import, in up to 50 `.mbox` files, one `.zip`, or 500 `.eml` files, one import at a time for every user of the server. The page sends the files in pieces of 8 MB, so the proxy's 25 MB request limit is no problem, and an upload that is cut off can be continued by choosing the same files again. An upload left unfinished for 24 hours is dropped.

Import old mail **before** importing bank statements for the same period. Statement import skips rows already captured from mail, but mail import does not check statement rows.

### Apple Mail

In Apple Mail choose Mailbox, then Export Mailbox, and pick a folder. Apple writes a folder named after the mailbox (ending `.mbox`) holding a file called `mbox`. On the import page choose "Choose a folder" and pick that folder (or the folder holding several exported mailboxes). A `.zip` of the folder works too. The file `table_of_contents` is ignored. The server needs free disk space of about twice the upload size.

### Gmail

1. In Gmail, make a label, for example "Bank alerts".
2. Search for the bank and card mails, for example `from:(alerts@hdfcbank.net OR alerts@icicibank.com)`, select them all and apply the label.
3. Open [takeout.google.com](https://takeout.google.com). Choose Deselect all, then tick Mail.
4. Under Mail choose "All Mail data included", untick "Include all messages in Mail", and tick only your label.
5. Create the export. Google emails you a link to the archive (a `.zip` or `.tgz` file). Download and unzip it. The file is `Takeout/Mail/<label>.mbox`.
6. Choose that file on the Import old mail page.

### Outlook

1. Outlook for Mac and the new Outlook for Windows: select the mails and drag them to a folder on your computer, or use File, then Save as. Each one becomes an `.eml` file.
2. Classic Outlook for Windows saves `.msg` files, which Paisa cannot read. Use Outlook on the web instead: open the message, choose the `...` menu, then Download, then "Download as EML". Repeat for each message.
3. Choose up to 500 of the `.eml` files on the Import old mail page.
