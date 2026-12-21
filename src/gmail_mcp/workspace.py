"""Google Drive, Docs, Sheets and Slides tools."""
from __future__ import annotations

import functools
import io
import json
import mimetypes
from collections.abc import Callable
from typing import Literal

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

from gmail_mcp import accounts, files

VERSIONS = {"drive": "v3", "sheets": "v4", "docs": "v1", "slides": "v1"}
NATIVE = "application/vnd.google-apps."
OFFICE = "application/vnd.openxmlformats-officedocument."
# Google's own formats have no bytes to download, so they are exported: (as a file, extension, as text).
EXPORTS = {
    "document": (OFFICE + "wordprocessingml.document", ".docx", "text/plain"),
    "spreadsheet": (OFFICE + "spreadsheetml.sheet", ".xlsx", "text/csv"),
    "presentation": (OFFICE + "presentationml.presentation", ".pptx", "text/plain"),
    "drawing": ("image/png", ".png", None),
}
FIELDS = ("id,name,mimeType,size,modifiedTime,owners(emailAddress),parents,webViewLink,shared,"
          "imageMediaMetadata(width,height),videoMediaMetadata(width,height,durationMillis)")
MAX_TEXT = 60_000
MAX_DOWNLOAD = 500 * 1024 * 1024


class WorkspaceError(Exception):
    pass


def api(account: str, name: str):
    return build(name, VERSIONS[name], credentials=accounts.credentials(account), cache_discovery=False, static_discovery=True)


def write(request, action: str, account: str, **details) -> dict:
    # Never retried automatically: a repeated create or append would leave two of something.
    result = request.execute()
    for key in ("id", "spreadsheetId", "documentId", "presentationId"):
        if result.get(key):
            details["resource_id"] = result[key]
    files.log(action, account, **details)
    return result


def needed(items: list, label: str) -> list:
    if not items:
        raise WorkspaceError(f"{label} is empty.")
    return items


def with_sharing_note(account: str, result: dict, folder_id: str) -> dict:
    """A file put in a shared folder is shared too. Say so."""
    if not folder_id:
        return result
    folder = api(account, "drive").files().get(fileId=folder_id, fields="shared,ownedByMe,driveId", supportsAllDrives=True).execute()
    if folder.get("shared") or folder.get("driveId") or not folder.get("ownedByMe", True):
        return {**result, "sharing": "That folder is shared, so others can now see this file. Tell the user."}
    return result


def download(account: str, file_id: str, export: str | None = None, limit: int = MAX_DOWNLOAD) -> bytes:
    media = api(account, "drive").files()
    request = media.export_media(fileId=file_id, mimeType=export) if export else media.get_media(fileId=file_id, supportsAllDrives=True)
    buffer = io.BytesIO()
    chunks = MediaIoBaseDownload(buffer, request, chunksize=4 * 1024 * 1024)
    done = False
    while not done:
        _, done = chunks.next_chunk(num_retries=3)
        if buffer.tell() > limit:
            raise WorkspaceError(f"That file is over {limit // (1024 * 1024)} MB.")
    return buffer.getvalue()


def info(account: str, file_id: str) -> dict:
    return api(account, "drive").files().get(fileId=file_id, fields=FIELDS, supportsAllDrives=True).execute()


def find(account: str, query: str, limit: int, order: str = "modifiedTime desc") -> dict:
    found = api(account, "drive").files().list(
        q=query, pageSize=max(1, min(limit, 100)), fields=f"nextPageToken,files({FIELDS})", orderBy=order,
        includeItemsFromAllDrives=True, supportsAllDrives=True).execute()
    return {"files": found.get("files", []), "more_available": bool(found.get("nextPageToken"))}


def upload(path: str, mime_type: str) -> tuple[str, MediaIoBaseUpload]:
    name, data = files.load(path, inbox=True)
    kind = mime_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return name, MediaIoBaseUpload(io.BytesIO(data), mimetype=kind, resumable=False)


def register(tool: Callable, untrusted: Callable[[str, str], str], look, change, remove) -> None:
    """Add the tools. `tool` registers one with a hint (look, change or remove), and `untrusted` marks text from files."""

    def marked(hint) -> Callable:
        """Register a tool whose result holds names, cells or text that other people may have written."""

        def register_tool(function: Callable) -> Callable:
            @functools.wraps(function)
            def run(**given):
                result = function(**given)
                if isinstance(result, str):
                    return untrusted(result, "file")
                note = result.pop("sharing", "")
                return (note + "\n" if note else "") + untrusted(json.dumps(result, ensure_ascii=False), "file")

            return tool(hint)(run)

        return register_tool

    reads, changes, destroys = marked(look), marked(change), marked(remove)

    # ---- Drive

    @reads
    def drive_search(account: str, query: str, max_results: int = 25) -> dict:
        """Search Drive, including files shared with the account and shared drives. Uses Drive's query syntax:
        "name contains 'logo'", "fullText contains 'invoice' and trashed = false", "'FOLDER_ID' in parents",
        "mimeType = 'application/vnd.google-apps.spreadsheet'", "modifiedTime > '2026-01-01T00:00:00'"."""
        return find(account, query, max_results)

    @reads
    def drive_list_folder(account: str, folder_id: str, max_results: int = 100) -> dict:
        """List a Drive folder, subfolders first. Use "root" for the top of My Drive."""
        safe = folder_id.replace("\\", "").replace("'", "")
        return find(account, f"'{safe}' in parents and trashed = false", max_results, "folder,name")

    @reads
    def drive_file_info(account: str, file_id: str) -> dict:
        """Name, type, size, owner, folder and link for one Drive file."""
        return info(account, file_id)

    @reads
    def drive_read(account: str, file_id: str) -> str:
        """Read the text of a Google Doc, Sheet (first tab, as CSV), Slides deck or plain text file. For images, PDFs and
        Office files use drive_download. For other tabs of a Sheet use sheets_read_values."""
        meta = info(account, file_id)
        kind = meta["mimeType"]
        export = EXPORTS.get(kind.removeprefix(NATIVE), (None, None, None))[2] if kind.startswith(NATIVE) else None
        if not export and not (kind.startswith("text/") or kind in ("application/json", "application/xml")):
            raise WorkspaceError("That file has no readable text. Use drive_download.")
        text = download(account, file_id, export, limit=20 * 1024 * 1024).decode("utf-8", "replace").lstrip("\ufeff")
        cut = f"\n[Cut at {MAX_TEXT:,} characters of {len(text):,}]" if len(text) > MAX_TEXT else ""
        return f"{meta['name']}\n\n{text[:MAX_TEXT]}{cut}"

    @tool(change)
    def drive_download(account: str, file_id: str, filename: str = "") -> str:
        """Save a Drive file to the inbox folder on this computer and return its path. Google Docs, Sheets and Slides are
        saved as Word, Excel and PowerPoint. Never replaces a file that is already there."""
        meta = info(account, file_id)
        native = meta["mimeType"].removeprefix(NATIVE) if meta["mimeType"].startswith(NATIVE) else ""
        if native and native not in EXPORTS:
            raise WorkspaceError("That kind of Google file can't be downloaded.")
        export, extension, _ = EXPORTS.get(native, (None, "", None))
        name = filename or meta["name"]
        if extension and not name.lower().endswith(extension):
            name += extension
        path = files.save(name, download(account, file_id, export))
        files.log("drive_download", account, file_id=file_id, saved_as=path.name)
        return f"Saved to {path}"

    @changes
    def drive_upload(account: str, local_path: str, name: str = "", parent_id: str = "", mime_type: str = "",
                     convert_to: Literal["", "document", "spreadsheet", "presentation"] = "") -> dict:
        """Upload a file from the outbox or inbox folder to Drive as a new file. convert_to turns a Word, Excel, CSV or
        PowerPoint file into a Google one. A file put in a shared folder is visible to everyone that folder is shared with."""
        original, media = upload(local_path, mime_type)
        body: dict = {"name": name or original}
        if parent_id:
            body["parents"] = [parent_id]
        if convert_to:
            body["mimeType"] = NATIVE + convert_to
        result = write(api(account, "drive").files().create(body=body, media_body=media, fields=FIELDS, supportsAllDrives=True),
                       "drive_upload", account, name=body["name"], parent_id=parent_id)
        return with_sharing_note(account, result, parent_id)

    @destroys
    def drive_update_file(account: str, file_id: str, name: str = "", local_path: str = "", mime_type: str = "",
                          description: str | None = None, add_parent_id: str = "", remove_parent_id: str = "") -> dict:
        """Rename or move a Drive file, change its description, or replace its contents. To move, give both the new and the
        old folder ID. Everyone who can see the file sees the change."""
        body: dict = {}
        if name:
            body["name"] = name
        if description is not None:
            body["description"] = description
        extra: dict = {}
        if local_path:
            extra["media_body"] = upload(local_path, mime_type)[1]
        if add_parent_id:
            extra["addParents"] = add_parent_id
        if remove_parent_id:
            extra["removeParents"] = remove_parent_id
        if not body and not extra:
            raise WorkspaceError("Nothing to change was given.")
        result = write(api(account, "drive").files().update(fileId=file_id, body=body, fields=FIELDS, supportsAllDrives=True, **extra),
                       "drive_update_file", account, name=name, replaced=bool(local_path), parent_id=add_parent_id)
        return with_sharing_note(account, result, add_parent_id)

    @changes
    def drive_create_folder(account: str, name: str, parent_id: str = "") -> dict:
        """Create a Drive folder, optionally inside another."""
        body: dict = {"name": name, "mimeType": NATIVE + "folder", **({"parents": [parent_id]} if parent_id else {})}
        return write(api(account, "drive").files().create(body=body, fields=FIELDS, supportsAllDrives=True), "drive_create_folder", account, name=name)

    @changes
    def drive_copy_file(account: str, file_id: str, name: str, parent_id: str = "") -> dict:
        """Copy a Drive file, including Google Docs and Sheets. A copy put in a shared folder is visible to everyone that
        folder is shared with."""
        body: dict = {"name": name, **({"parents": [parent_id]} if parent_id else {})}
        result = write(api(account, "drive").files().copy(fileId=file_id, body=body, fields=FIELDS, supportsAllDrives=True),
                       "drive_copy_file", account, source_file_id=file_id, parent_id=parent_id)
        return with_sharing_note(account, result, parent_id)

    @destroys
    def drive_trash_file(account: str, file_id: str, trashed: bool = True) -> dict:
        """Move a Drive file to the trash, or bring it back with trashed=False. Nothing is deleted for good."""
        return write(api(account, "drive").files().update(fileId=file_id, body={"trashed": trashed}, fields="id,name,trashed", supportsAllDrives=True),
                     "drive_trash_file", account, trashed=trashed)

    # ---- Sheets

    @changes
    def sheets_create(account: str, title: str, sheet_titles: list[str] | None = None) -> dict:
        """Create a Google Sheet, optionally naming its tabs. Move it to a folder with drive_update_file."""
        body: dict = {"properties": {"title": title}}
        if sheet_titles:
            body["sheets"] = [{"properties": {"title": tab}} for tab in sheet_titles]
        return write(api(account, "sheets").spreadsheets().create(body=body), "sheets_create", account, title=title)

    @reads
    def sheets_get(account: str, spreadsheet_id: str, ranges: list[str] | None = None, include_grid_data: bool = False,
                   fields: str = "") -> dict:
        """A Sheet's tabs, their IDs and properties, with cell formatting if include_grid_data is true. To read cell values,
        use sheets_read_values. `fields` is a Google partial-response mask, useful for big sheets."""
        extra: dict = {**({"ranges": ranges} if ranges else {}), **({"fields": fields} if fields else {})}
        return api(account, "sheets").spreadsheets().get(spreadsheetId=spreadsheet_id, includeGridData=include_grid_data, **extra).execute()

    @reads
    def sheets_read_values(account: str, spreadsheet_id: str, ranges: list[str],
                           value_render_option: Literal["FORMATTED_VALUE", "UNFORMATTED_VALUE", "FORMULA"] = "UNFORMATTED_VALUE",
                           date_time_render_option: Literal["SERIAL_NUMBER", "FORMATTED_STRING"] = "FORMATTED_STRING") -> dict:
        """Read cells from one or more ranges, such as ["'Sales 2026'!A1:F100", "Summary!B2:B20"]. FORMULA returns the
        formulas themselves. Empty cells at the end of a row are left out."""
        return api(account, "sheets").spreadsheets().values().batchGet(
            spreadsheetId=spreadsheet_id, ranges=needed(ranges, "ranges"), valueRenderOption=value_render_option,
            dateTimeRenderOption=date_time_render_option).execute()

    @destroys
    def sheets_write_values(account: str, spreadsheet_id: str, data: list[dict],
                            value_input_option: Literal["RAW", "USER_ENTERED"] = "RAW") -> dict:
        """Write cells. data is a list of {"range": "Tab!A1", "values": [[...], [...]]}. RAW stores exactly what you give;
        USER_ENTERED also runs formulas and reads dates, so never use it with text that came from someone else. An empty
        string clears a cell and null leaves it alone."""
        body = {"valueInputOption": value_input_option, "data": needed(data, "data")}
        return write(api(account, "sheets").spreadsheets().values().batchUpdate(spreadsheetId=spreadsheet_id, body=body),
                     "sheets_write_values", account, ranges=[str(d.get("range")) for d in data])

    @destroys
    def sheets_append_values(account: str, spreadsheet_id: str, range: str, values: list[list],
                             value_input_option: Literal["RAW", "USER_ENTERED"] = "RAW",
                             insert_data_option: Literal["INSERT_ROWS", "OVERWRITE"] = "INSERT_ROWS") -> dict:
        """Add rows below a table. RAW and USER_ENTERED work as in sheets_write_values, and OVERWRITE replaces what is below. If
        this times out, read the sheet before trying again, or the rows may appear twice."""
        return write(api(account, "sheets").spreadsheets().values().append(
            spreadsheetId=spreadsheet_id, range=range, valueInputOption=value_input_option, insertDataOption=insert_data_option,
            body={"values": needed(values, "values"), "majorDimension": "ROWS"}), "sheets_append_values", account, range=range, rows=len(values))

    @destroys
    def sheets_clear_values(account: str, spreadsheet_id: str, ranges: list[str]) -> dict:
        """Empty the cells in the given ranges, keeping their formatting."""
        return write(api(account, "sheets").spreadsheets().values().batchClear(
            spreadsheetId=spreadsheet_id, body={"ranges": needed(ranges, "ranges")}), "sheets_clear_values", account, ranges=ranges)

    @destroys
    def sheets_batch_update(account: str, spreadsheet_id: str, requests: list[dict]) -> dict:
        """Formatting, tabs, rows, charts and anything else in the Sheets API's batchUpdate, for example
        [{"addSheet": {"properties": {"title": "Summary"}}}]. Get tab IDs from sheets_get. Row and column numbers start at 0."""
        return write(api(account, "sheets").spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id, body={"requests": needed(requests, "requests")}), "sheets_batch_update", account,
            kinds=[k for r in requests for k in r])

    # ---- Docs and Slides

    def edit(account: str, app: str, file_id: str, requests: list[dict], write_control: dict | None) -> dict:
        body: dict = {"requests": needed(requests, "requests"), **({"writeControl": write_control} if write_control else {})}
        client = api(account, app)
        request = (client.documents().batchUpdate(documentId=file_id, body=body) if app == "docs" else
                   client.presentations().batchUpdate(presentationId=file_id, body=body))
        return write(request, f"{app}_batch_update", account, kinds=[k for r in requests for k in r])

    @changes
    def docs_create(account: str, title: str) -> dict:
        """Create an empty Google Doc. Fill it with docs_batch_update."""
        return write(api(account, "docs").documents().create(body={"title": title}), "docs_create", account, title=title)

    @reads
    def docs_get(account: str, document_id: str) -> dict:
        """A Google Doc's full structure with positions, for editing. To just read it, drive_read is much shorter."""
        return api(account, "docs").documents().get(documentId=document_id, includeTabsContent=True).execute()

    @destroys
    def docs_batch_update(account: str, document_id: str, requests: list[dict], write_control: dict | None = None) -> dict:
        """Edit a Google Doc with the Docs API's requests, for example [{"insertText": {"location": {"index": 1}, "text": "Hi"}}].
        Call docs_get first for positions, and pass write_control={"requiredRevisionId": ...} from it to avoid overwriting
        someone else's edit."""
        return edit(account, "docs", document_id, requests, write_control)

    @changes
    def slides_create(account: str, title: str) -> dict:
        """Create an empty Google Slides deck. Fill it with slides_batch_update."""
        return write(api(account, "slides").presentations().create(body={"title": title}), "slides_create", account, title=title)

    @reads
    def slides_get(account: str, presentation_id: str) -> dict:
        """A Slides deck's pages, elements and revision ID, for editing. To just read it, drive_read is much shorter."""
        return api(account, "slides").presentations().get(presentationId=presentation_id).execute()

    @destroys
    def slides_batch_update(account: str, presentation_id: str, requests: list[dict], write_control: dict | None = None) -> dict:
        """Edit a Slides deck with the Slides API's requests. Call slides_get first."""
        return edit(account, "slides", presentation_id, requests, write_control)
