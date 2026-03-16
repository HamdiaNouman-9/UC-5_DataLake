"""
drive_cleanup.py - Google Drive cleanup utilities
─────────────────────────────────────────────────────────────────────────────
Provides functions to clean up Drive folders and start fresh.
"""

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
import os
import config
from datetime import datetime


def get_drive_service():
    """Get authenticated Drive service (same as in storage.py)"""
    creds = None
    SCOPES = ["https://www.googleapis.com/auth/drive"]

    if os.path.exists(config.GDRIVE_TOKEN_PATH):
        creds = Credentials.from_authorized_user_file(config.GDRIVE_TOKEN_PATH, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                config.GDRIVE_CREDENTIALS_PATH, SCOPES
            )
            creds = flow.run_local_server(port=0)

        with open(config.GDRIVE_TOKEN_PATH, "w") as fh:
            fh.write(creds.to_json())

    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_all_folders(service, parent_id=None):
    """List all folders in Drive (recursively)"""
    parent = parent_id or config.GDRIVE_ROOT_FOLDER_ID or "root"

    query = f"mimeType='application/vnd.google-apps.folder' and trashed=false"
    if parent != "root":
        query += f" and '{parent}' in parents"

    folders = []
    page_token = None

    while True:
        response = service.files().list(
            q=query,
            spaces="drive",
            fields="nextPageToken, files(id, name, parents)",
            pageToken=page_token
        ).execute()

        folders.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return folders


def cleanup_drive_folders(mode="move", target_folder_id=None):
    """
    Clean up Drive folders to start fresh.

    Args:
        mode: "delete" to permanently delete, "move" to move to a backup folder
        target_folder_id: Folder ID to move files to (required if mode="move")

    Returns:
        dict with cleanup statistics
    """
    print(f"\n[Drive Cleanup] Starting cleanup in mode: {mode}")

    service = get_drive_service()
    stats = {
        "folders_deleted": 0,
        "files_moved": 0,
        "errors": []
    }

    try:
        # Find all folders under root
        root_id = config.GDRIVE_ROOT_FOLDER_ID or "root"
        folders = list_all_folders(service, root_id)

        print(f"Found {len(folders)} folders to process")

        # Create backup folder if in move mode
        backup_folder_id = None
        if mode == "move" and target_folder_id:
            backup_folder_id = target_folder_id
        elif mode == "move":
            # Create a timestamped backup folder
            backup_meta = {
                "name": f"backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [root_id]
            }
            backup = service.files().create(body=backup_meta, fields="id").execute()
            backup_folder_id = backup["id"]
            print(f"Created backup folder: {backup_meta['name']} ({backup_folder_id})")

        # Process each folder
        for folder in folders:
            try:
                folder_name = folder["name"]
                folder_id = folder["id"]

                if mode == "delete":
                    # Permanently delete
                    service.files().delete(fileId=folder_id).execute()
                    stats["folders_deleted"] += 1
                    print(f"  Deleted: {folder_name}")

                elif mode == "move" and backup_folder_id:
                    # Move to backup folder
                    service.files().update(
                        fileId=folder_id,
                        addParents=backup_folder_id,
                        removeParents=root_id,
                        fields="id, parents"
                    ).execute()
                    stats["files_moved"] += 1
                    print(f"  Moved: {folder_name}")

            except Exception as e:
                error_msg = f"Failed to process {folder.get('name')}: {e}"
                stats["errors"].append(error_msg)
                print(f"  Error: {error_msg}")

        # If moving, also move all files in root
        if mode == "move" and backup_folder_id:
            # Find all files in root
            query = f"mimeType!='application/vnd.google-apps.folder' and '{root_id}' in parents and trashed=false"
            files = service.files().list(q=query, fields="files(id, name)").execute().get("files", [])

            for file in files:
                try:
                    service.files().update(
                        fileId=file["id"],
                        addParents=backup_folder_id,
                        removeParents=root_id,
                        fields="id, parents"
                    ).execute()
                    stats["files_moved"] += 1
                    print(f"  Moved file: {file['name']}")
                except Exception as e:
                    error_msg = f"Failed to move file {file.get('name')}: {e}"
                    stats["errors"].append(error_msg)

    except Exception as e:
        stats["errors"].append(f"Cleanup failed: {e}")

    print(f"\nCleanup complete: {stats}")
    return stats


def reset_drive_state():
    """
    Comprehensive reset: Move all existing data to backup and clear caches.
    """
    print("\n" + "=" * 60)
    print("RESETTING GOOGLE DRIVE STATE")
    print("=" * 60)

    # First, move all existing content to backup
    stats = cleanup_drive_folders(mode="move")

    # Clear local token to force re-auth if needed
    if os.path.exists(config.GDRIVE_TOKEN_PATH):
        backup_token = config.GDRIVE_TOKEN_PATH + ".backup"
        os.rename(config.GDRIVE_TOKEN_PATH, backup_token)
        print(f"\nToken backed up to: {backup_token}")

    # Clear folder cache
    import storage
    storage._folder_cache.clear()

    print("\n" + "=" * 60)
    print("RESET COMPLETE - Ready for fresh start")
    print("=" * 60)

    return stats


if __name__ == "__main__":
    # Run this script directly to clean up Drive
    import argparse

    parser = argparse.ArgumentParser(description="Clean up Google Drive folders")
    parser.add_argument("--mode", choices=["delete", "move", "reset"],
                        default="move", help="Cleanup mode")
    parser.add_argument("--target-folder", help="Target folder ID for move mode")

    args = parser.parse_args()

    if args.mode == "reset":
        reset_drive_state()
    else:
        cleanup_drive_folders(mode=args.mode, target_folder_id=args.target_folder)