"""
tax_processor.py
================
Core business logic for Tax Report Processing, Renaming, Local Storage,
Rolling 3-Month Lifecycle, and Google Drive Synchronization.
"""

import os
import re
import time
import shutil
import stat
import subprocess
import json
import zipfile
from datetime import datetime
import openpyxl
import csv
import io
import base64
import requests
import threading
import concurrent.futures
import uuid
from html.parser import HTMLParser
import xml.etree.ElementTree as ET

# Optional Google Drive API imports
try:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
    GDRIVE_LIBS_AVAILABLE = True
except ImportError:
    GDRIVE_LIBS_AVAILABLE = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TAX_STORAGE_DIR = os.path.join(BASE_DIR, 'tax_reports')
CONFIG_FILE = os.path.join(BASE_DIR, 'tax_config.json')

VALID_REPORT_TYPES = ['SALE', 'RETURN']
VALID_PLATFORMS = ['AJIO', 'MYNTRA', 'FLIPKART']
PLATFORM_SUFFIX = {
    'AJIO': 'A',
    'MYNTRA': 'M',
    'FLIPKART': 'F'
}

MONTH_ORDER = [
    'jan', 'feb', 'mar', 'apr', 'may', 'jun',
    'jul', 'aug', 'sep', 'oct', 'nov', 'dec'
]

# -------------------------------------------------------------------------
# Configuration Helpers
# -------------------------------------------------------------------------

def load_tax_config():
    default_cfg = {
        'folder_id': os.environ.get('TAX_DRIVE_FOLDER_ID', '1aFmrWvPx-0QHkIkhieB-a9F2r9Zi8OOu'),
        'gas_url': os.environ.get('TAX_DRIVE_GAS_URL', ''),
        'enabled': True,
        'last_sync': None
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                default_cfg.update(data)
        except Exception:
            pass

    # Environment variables take top priority (ideal for Render deployment)
    env_folder_id = os.environ.get('TAX_DRIVE_FOLDER_ID') or os.environ.get('DRIVE_FOLDER_ID') or os.environ.get('GOOGLE_DRIVE_FOLDER_ID')
    if env_folder_id:
        default_cfg['folder_id'] = env_folder_id.strip()

    env_gas_url = os.environ.get('TAX_DRIVE_GAS_URL') or os.environ.get('GOOGLE_APPS_SCRIPT_URL') or os.environ.get('GAS_URL')
    if env_gas_url:
        default_cfg['gas_url'] = env_gas_url.strip()

    return default_cfg

def save_tax_config(cfg):
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, indent=2)
    return True

# -------------------------------------------------------------------------
# Google Drive Sync Manifest (Tracks Red vs Green per-file status)
# -------------------------------------------------------------------------

SYNC_MANIFEST_FILE = os.path.join(TAX_STORAGE_DIR, 'tax_sync_manifest.json')

def load_sync_manifest():
    if os.path.exists(SYNC_MANIFEST_FILE):
        try:
            with open(SYNC_MANIFEST_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_sync_manifest(manifest):
    try:
        os.makedirs(TAX_STORAGE_DIR, exist_ok=True)
        with open(SYNC_MANIFEST_FILE, 'w', encoding='utf-8') as f:
            json.dump(manifest, f, indent=2)
    except Exception as e:
        print(f"Error saving sync manifest: {e}")

def normalize_report_type(report_type):
    if not report_type:
        return 'SALE'
    rt = str(report_type).strip().upper()
    if 'RET' in rt or 'CREDIT' in rt or rt == 'CN':
        return 'RETURN'
    return 'SALE'


def get_tax_month_dir(platform, month, report_type='SALE'):
    return os.path.join(
        TAX_STORAGE_DIR,
        normalize_report_type(report_type),
        normalize_platform(platform),
        normalize_month(month)
    )


def get_file_sync_key(platform, month, filename, is_old=False, report_type='SALE'):
    rt = normalize_report_type(report_type)
    p = normalize_platform(platform)
    m = normalize_month(month)
    if is_old:
        return f"{rt}/{p}/{m}/old/{filename}"
    return f"{rt}/{p}/{m}/{filename}"


def _parse_sync_key(sync_key):
    parts = str(sync_key or '').split('/')
    if len(parts) >= 4 and parts[0].upper() in VALID_REPORT_TYPES:
        rt = normalize_report_type(parts[0])
        p = normalize_platform(parts[1])
        m = normalize_month(parts[2])
        is_old = (len(parts) >= 5 and parts[3] == 'old')
        fn = parts[4] if is_old else parts[3]
        return rt, p, m, is_old, fn
    if len(parts) >= 3:
        p = normalize_platform(parts[0])
        m = normalize_month(parts[1])
        is_old = (len(parts) >= 4 and parts[2] == 'old')
        fn = parts[3] if is_old else parts[2]
        return 'SALE', p, m, is_old, fn
    return None


def mark_file_synced(platform, month, filename, drive_file_id=None, is_old=False, party_code=None, report_type='SALE'):
    manifest = load_sync_manifest()
    key = get_file_sync_key(platform, month, filename, is_old=is_old, report_type=report_type)
    existing = manifest.get(key, {})
    manifest[key] = {
        'synced': True,
        'pending_upload': False,
        'synced_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'drive_file_id': drive_file_id or existing.get('drive_file_id', ''),
        'party_code': party_code or existing.get('party_code', '')
    }
    save_sync_manifest(manifest)

def mark_file_unsynced(platform, month, filename, is_old=False, party_code=None, pending_upload=True, report_type='SALE'):
    manifest = load_sync_manifest()
    key = get_file_sync_key(platform, month, filename, is_old=is_old, report_type=report_type)
    existing = manifest.get(key, {})
    manifest[key] = {
        'synced': False,
        'pending_upload': pending_upload,
        'synced_at': None,
        'drive_file_id': '',
        'party_code': party_code or existing.get('party_code', '')
    }
    save_sync_manifest(manifest)

def is_file_synced(platform, month, filename, is_old=False, manifest=None, report_type='SALE'):
    if manifest is None:
        manifest = load_sync_manifest()
    key = get_file_sync_key(platform, month, filename, is_old=is_old, report_type=report_type)
    rec = manifest.get(key)
    return bool(rec and rec.get('synced'))

def remove_from_sync_manifest(platform, month, filename=None, is_old=False, report_type='SALE'):
    manifest = load_sync_manifest()
    rt = normalize_report_type(report_type)
    p = normalize_platform(platform)
    m = normalize_month(month)
    if filename:
        key = get_file_sync_key(p, m, filename, is_old=is_old, report_type=rt)
        manifest.pop(key, None)
    else:
        prefix = f"{rt}/{p}/{m}/"
        keys_to_del = [k for k in list(manifest.keys()) if k.startswith(prefix)]
        for k in keys_to_del:
            manifest.pop(k, None)
    save_sync_manifest(manifest)

def rename_in_sync_manifest(platform, month, old_filename, new_filename, report_type='SALE'):
    manifest = load_sync_manifest()
    old_key = get_file_sync_key(platform, month, old_filename, report_type=report_type)
    new_key = get_file_sync_key(platform, month, new_filename, report_type=report_type)
    if old_key in manifest:
        manifest[new_key] = manifest.pop(old_key)
        save_sync_manifest(manifest)

def safe_rmtree(path):
    """Safely removes a directory tree on Windows/OneDrive without permission errors."""
    if not path or not os.path.exists(path):
        return
    def _onerror(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass
    try:
        shutil.rmtree(path, onerror=_onerror)
    except Exception:
        try:
            subprocess.run(f'cmd /c "rmdir /s /q \\"{path}\\""', shell=True, check=False)
        except Exception:
            pass

# -------------------------------------------------------------------------
# Google Apps Script Web App Integration (Zero Quota Limits)
# -------------------------------------------------------------------------

def upload_to_gas(gas_url, local_path, filename, platform, month, party_code, root_folder_id, report_type='SALE'):
    if not gas_url:
        return {'success': False, 'error': 'No GAS URL configured'}
    try:
        with open(local_path, 'rb') as f:
            b64_content = base64.b64encode(f.read()).decode('utf-8')
            
        mimetype = 'text/csv' if filename.lower().endswith('.csv') else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        payload = {
            'action': 'upload',
            'report_type': normalize_report_type(report_type),
            'platform': platform,
            'month': month,
            'filename': filename,
            'party_code': party_code,
            'content': b64_content,
            'mimetype': mimetype,
            'root_folder_id': root_folder_id
        }
        res = requests.post(gas_url, json=payload, timeout=40)
        return res.json()
    except Exception as e:
        print(f"Error calling GAS upload ({filename}): {e}")
        return {'success': False, 'error': str(e)}

def rename_in_gas(gas_url, platform, month, old_filename, new_filename, root_folder_id, report_type='SALE'):
    if not gas_url:
        return {'success': False, 'error': 'No GAS URL configured'}
    try:
        payload = {
            'action': 'rename',
            'report_type': normalize_report_type(report_type),
            'platform': platform,
            'month': month,
            'old_filename': old_filename,
            'new_filename': new_filename,
            'root_folder_id': root_folder_id
        }
        res = requests.post(gas_url, json=payload, timeout=20)
        return res.json()
    except Exception as e:
        return {'success': False, 'error': str(e)}

def delete_in_gas(gas_url, platform, month, filename, is_old, root_folder_id, report_type='SALE'):
    if not gas_url:
        return {'success': False, 'error': 'No GAS URL configured'}
    try:
        payload = {
            'action': 'delete',
            'report_type': normalize_report_type(report_type),
            'platform': platform,
            'month': month,
            'filename': filename,
            'is_old': is_old,
            'root_folder_id': root_folder_id
        }
        res = requests.post(gas_url, json=payload, timeout=20)
        return res.json()
    except Exception as e:
        return {'success': False, 'error': str(e)}

def delete_all_in_gas(gas_url, platform, month, include_old, root_folder_id, report_type='SALE'):
    if not gas_url:
        return {'success': False, 'error': 'No GAS URL configured'}
    try:
        payload = {
            'action': 'delete_all',
            'report_type': normalize_report_type(report_type),
            'platform': platform,
            'month': month,
            'include_old': include_old,
            'root_folder_id': root_folder_id
        }
        res = requests.post(gas_url, json=payload, timeout=30)
        return res.json()
    except Exception as e:
        return {'success': False, 'error': str(e)}


def is_invalid_drive_html(content, content_type=''):
    """
    Returns True if downloaded bytes are a Google Sign-In / Drive interstitial /
    error HTML page rather than a real CSV/Excel tax report (preserving valid
    HTML-table .xls exports).
    """
    if not content:
        return True
    head = content[:8192].lstrip().lower()
    if not head.startswith((b'<!doctype html', b'<html')):
        return False

    auth_markers = (
        b'accounts.google.com',
        b'servicelogin',
        b'sign in - google accounts',
        b'drive-viewer',
        b'download_warning',
        b'uc-download-link',
        b'google drive - quota exceeded',
        b'google drive - virus scan warning',
    )
    if any(marker in head for marker in auth_markers):
        return True

    if 'text/html' in (content_type or '').lower() and b'<table' not in head:
        return True

    return False


def is_invalid_drive_html_file(file_path):
    """Checks whether an on-disk file is an accidentally cached Drive HTML page."""
    try:
        with open(file_path, 'rb') as f:
            head = f.read(8192)
        return is_invalid_drive_html(head, content_type='text/html')
    except Exception:
        return False


def cache_tax_file_bytes(target_path, content):
    """Best-effort atomic write to cache a downloaded Drive file onto local disk."""
    if not target_path or not content:
        return False
    try:
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        tmp_path = f"{target_path}.tmp.{uuid.uuid4().hex[:8]}"
        with open(tmp_path, 'wb') as f:
            f.write(content)
        os.replace(tmp_path, target_path)
        return True
    except Exception as e:
        print(f"Warning: could not cache tax file {target_path}: {e}")
        return False


def fetch_tax_file_from_drive(drive_file_id, timeout=45, session=None):
    """
    Downloads a tax report file's raw bytes from Google Drive safely:
      1. Google Drive Service Account API (if configured)
      2. Google Apps Script Web App (`zip_download_file` action)
      3. Direct Drive URL fallback ONLY if response is not a Google Sign-In/error HTML page.
    """
    if not drive_file_id:
        return None

    # 1. Service Account Drive API
    if gdrive.is_connected and gdrive.service:
        raw = gdrive.download_file_bytes(drive_file_id)
        if raw and not is_invalid_drive_html(raw):
            return raw

    # 2. Google Apps Script Web App (authorized as Drive owner, avoids Sign-In HTML)
    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    if gas_url:
        try:
            http = session or requests
            res = http.post(
                gas_url,
                json={'action': 'zip_download_file', 'file_id': drive_file_id},
                timeout=timeout
            )
            if res.status_code == 200:
                data = res.json()
                b64_content = data.get('content') if isinstance(data, dict) else None
                if data and data.get('success') and b64_content:
                    raw = base64.b64decode(b64_content)
                    if raw and not is_invalid_drive_html(raw):
                        return raw
        except Exception as e:
            print(f"Error downloading Drive file {drive_file_id} via GAS: {e}")

    # 3. Direct Drive fallback (works only for publicly shared files; rejects HTML auth pages)
    try:
        http = session or requests
        d_url = f"https://drive.google.com/uc?export=download&id={drive_file_id}"
        r = http.get(d_url, timeout=min(timeout, 25))
        if r.status_code == 200 and r.content:
            ct = r.headers.get('Content-Type', '')
            if not is_invalid_drive_html(r.content, content_type=ct):
                return r.content
            print(f"Rejected Google Sign-In/interstitial HTML for Drive file {drive_file_id}")
    except Exception as e:
        print(f"Error downloading Drive file {drive_file_id} directly: {e}")

    return None

TAX_SYNC_STATE_PATH = os.path.join(TAX_STORAGE_DIR, 'tax_sync_state.json')
_bg_sync_thread = None
_bg_sync_lock = threading.Lock()

def init_tax_storage():
    os.makedirs(TAX_STORAGE_DIR, exist_ok=True)
    for rt in VALID_REPORT_TYPES:
        for p in VALID_PLATFORMS:
            os.makedirs(os.path.join(TAX_STORAGE_DIR, rt, p), exist_ok=True)
    try:
        if os.path.exists(TAX_SYNC_STATE_PATH):
            with open(TAX_SYNC_STATE_PATH, 'r', encoding='utf-8') as f:
                st = json.load(f)
            if st.get('is_running'):
                st['is_running'] = False
                st['status_text'] = 'Server restarted; sync stopped.'
                with open(TAX_SYNC_STATE_PATH, 'w', encoding='utf-8') as f:
                    json.dump(st, f, indent=2)
    except Exception:
        pass

init_tax_storage()

def normalize_platform(platform):
    if not platform:
        return 'AJIO'
    p = str(platform).strip().upper()
    if 'MYNT' in p:
        return 'MYNTRA'
    if 'FLIP' in p or 'FK' in p:
        return 'FLIPKART'
    return 'AJIO'

def normalize_month(month_str):
    if not month_str:
        return datetime.now().strftime('%b').lower()
    m = str(month_str).strip().lower()
    # If full month name or date string passed, extract 3-letter month
    for short_m in MONTH_ORDER:
        if short_m in m:
            return short_m
    return m[:3]

# -------------------------------------------------------------------------
# Google Drive Engine
# -------------------------------------------------------------------------

class GoogleDriveManager:
    def __init__(self):
        self.service = None
        self.is_connected = False
        self.error_message = ""
        self.root_folder_id = ""
        self.folder_cache = {}  # path -> folder_id
        self._init_service()

    def _init_service(self):
        if not GDRIVE_LIBS_AVAILABLE:
            self.error_message = "Google Drive libraries not installed."
            return

        cfg = load_tax_config()
        self.root_folder_id = (cfg.get('folder_id') or '').strip()
        creds_path = cfg.get('credentials_path', '')

        if not creds_path or not os.path.exists(creds_path):
            self.error_message = "Service account not configured (Google Apps Script handles sync)"
            return

        try:
            creds = service_account.Credentials.from_service_account_file(
                creds_path,
                scopes=['https://www.googleapis.com/auth/drive']
            )
            self.service = build('drive', 'v3', credentials=creds, cache_discovery=False)
            
            # Verify credentials with a lightweight call
            if self.root_folder_id:
                try:
                    f = self.service.files().get(fileId=self.root_folder_id, fields='id, name').execute()
                    self.is_connected = True
                    self.error_message = ""
                except Exception as e:
                    self.error_message = f"Cannot access root folder ID: {str(e)}"
                    self.is_connected = False
            else:
                self.is_connected = True
                self.error_message = "Connected! (Enter Tax Reports Folder ID to enable auto-sync)"
        except Exception as e:
            self.error_message = f"Auth error: {str(e)}"
            self.is_connected = False

    def get_status(self):
        cfg = load_tax_config()
        creds_present = bool(cfg.get('credentials_path')) and os.path.exists(cfg.get('credentials_path', ''))
        return {
            'installed': GDRIVE_LIBS_AVAILABLE,
            'credentials_present': creds_present,
            'connected': self.is_connected and bool(self.root_folder_id),
            'root_folder_id': self.root_folder_id,
            'message': self.error_message if self.error_message else ("Drive Connected & Active" if self.is_connected else "Drive Not Connected")
        }

    def get_or_create_folder(self, folder_name, parent_id=None):
        if not self.service:
            return None
        parent = parent_id or self.root_folder_id
        if not parent:
            return None

        cache_key = f"{parent}/{folder_name}"
        if cache_key in self.folder_cache:
            return self.folder_cache[cache_key]

        try:
            # Query for existing folder
            query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{folder_name}' and '{parent}' in parents and trashed = false"
            res = self.service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
            files = res.get('files', [])
            if files:
                fid = files[0]['id']
                self.folder_cache[cache_key] = fid
                return fid

            # Create folder
            meta = {
                'name': folder_name,
                'mimeType': 'application/vnd.google-apps.folder',
                'parents': [parent]
            }
            folder = self.service.files().create(body=meta, fields='id').execute()
            fid = folder.get('id')
            self.folder_cache[cache_key] = fid
            return fid
        except Exception as e:
            print(f"Error in get_or_create_folder ({folder_name}): {e}")
            return None

    def upload_file(self, local_path, filename, parent_folder_id):
        if not self.service or not parent_folder_id:
            return None
        try:
            # Check if file already exists in target folder
            query = f"name = '{filename}' and '{parent_folder_id}' in parents and trashed = false"
            res = self.service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
            files = res.get('files', [])

            mime = 'text/csv' if local_path.lower().endswith('.csv') else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            media = MediaFileUpload(local_path, mimetype=mime, resumable=True)
            if files:
                # Update existing
                file_id = files[0]['id']
                updated = self.service.files().update(fileId=file_id, media_body=media, fields='id').execute()
                return updated.get('id')
            else:
                # Create new
                meta = {
                    'name': filename,
                    'parents': [parent_folder_id]
                }
                created = self.service.files().create(body=meta, media_body=media, fields='id').execute()
                return created.get('id')
        except Exception as e:
            print(f"Error uploading file to Drive ({filename}): {e}")
            return None

    def move_file(self, filename, from_folder_id, to_folder_id):
        if not self.service or not from_folder_id or not to_folder_id:
            return False
        try:
            query = f"name = '{filename}' and '{from_folder_id}' in parents and trashed = false"
            res = self.service.files().list(q=query, spaces='drive', fields='files(id, parents)').execute()
            files = res.get('files', [])
            if not files:
                return False
            
            file_id = files[0]['id']
            # Move file by updating parents
            self.service.files().update(
                fileId=file_id,
                addParents=to_folder_id,
                removeParents=from_folder_id,
                fields='id, parents'
            ).execute()
            return True
        except Exception as e:
            print(f"Error moving file in Drive ({filename}): {e}")
            return False

    def rename_file(self, old_filename, new_filename, parent_folder_id):
        if not self.service or not parent_folder_id:
            return False
        try:
            query = f"name = '{old_filename}' and '{parent_folder_id}' in parents and trashed = false"
            res = self.service.files().list(q=query, spaces='drive', fields='files(id)').execute()
            files = res.get('files', [])
            if not files:
                return False
            
            file_id = files[0]['id']
            self.service.files().update(fileId=file_id, body={'name': new_filename}).execute()
            return True
        except Exception as e:
            print(f"Error renaming file in Drive ({old_filename} -> {new_filename}): {e}")
            return False

    def delete_file(self, filename, parent_folder_id):
        if not self.service or not parent_folder_id:
            return False
        try:
            query = f"name = '{filename}' and '{parent_folder_id}' in parents and trashed = false"
            res = self.service.files().list(q=query, spaces='drive', fields='files(id)').execute()
            files = res.get('files', [])
            if not files:
                return False
            
            file_id = files[0]['id']
            self.service.files().delete(fileId=file_id).execute()
            return True
        except Exception as e:
            print(f"Error deleting file in Drive ({filename}): {e}")
            return False

    def delete_folder(self, folder_name, parent_folder_id):
        if not self.service or not parent_folder_id:
            return False
        try:
            query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{folder_name}' and '{parent_folder_id}' in parents and trashed = false"
            res = self.service.files().list(q=query, spaces='drive', fields='files(id)').execute()
            files = res.get('files', [])
            if not files:
                return False
            
            for f in files:
                self.service.files().delete(fileId=f['id']).execute()
            return True
        except Exception as e:
            print(f"Error deleting folder in Drive ({folder_name}): {e}")
            return False

    def download_file_bytes(self, file_id):
        if not self.service or not file_id:
            return None
        try:
            request_dl = self.service.files().get_media(fileId=file_id)
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, request_dl)
            done = False
            while not done:
                _, done = downloader.next_chunk()
            return buf.getvalue()
        except Exception as e:
            print(f"Error downloading file from Drive API ({file_id}): {e}")
            return None

# Global Drive Manager instance
gdrive = GoogleDriveManager()

def reload_gdrive_connection():
    global gdrive
    gdrive = GoogleDriveManager()
    return gdrive.get_status()

# -------------------------------------------------------------------------
# Excel Parser & Party Code Extractor
# -------------------------------------------------------------------------

class _HTMLTableRowExtractor(HTMLParser):
    """Lightweight stdlib HTML table parser for .xls files exported as HTML."""
    def __init__(self, max_rows=200):
        super().__init__()
        self.max_rows = max_rows
        self.rows = []
        self._in_row = False
        self._in_cell = False
        self._current_row = []
        self._current_cell = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == 'tr' and len(self.rows) < self.max_rows:
            self._in_row = True
            self._current_row = []
        elif t in ('td', 'th') and self._in_row:
            self._in_cell = True
            self._current_cell = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ('td', 'th') and self._in_cell:
            self._in_cell = False
            self._current_row.append(''.join(self._current_cell).strip())
        elif t == 'tr' and self._in_row:
            self._in_row = False
            if self._current_row:
                self.rows.append(self._current_row)

    def handle_data(self, data):
        if self._in_cell:
            self._current_cell.append(data)


def _row_has_data(row):
    return bool(row) and any(c is not None and str(c).strip() != '' for c in row)


def _ordered_sheet_indices(sheet_names):
    priority = [i for i, s in enumerate(sheet_names) if 'TAX' in s.upper() or 'REPORT' in s.upper()]
    rest = [i for i in range(len(sheet_names)) if i not in priority]
    return priority + rest


def _read_xls_rows(excel_path, max_rows=200):
    try:
        import xlrd
        wb = xlrd.open_workbook(excel_path, ignore_workbook_corruption=True)
        sheet_names = wb.sheet_names()
        best_rows = []
        for idx in _ordered_sheet_indices(sheet_names):
            sheet = wb.sheet_by_index(idx)
            candidate = [
                [sheet.cell_value(r, c) for c in range(sheet.ncols)]
                for r in range(min(max_rows, sheet.nrows))
            ]
            non_empty = sum(1 for r in candidate if _row_has_data(r))
            if non_empty > 1:
                return candidate
            if non_empty > 0 and not best_rows:
                best_rows = candidate
        return best_rows
    except Exception as e:
        print(f"Error inspecting XLS with xlrd: {e}")
        return []


def _read_xlsx_rows(excel_path, max_rows=200):
    wb = None
    fh = None
    try:
        fh = open(excel_path, 'rb')
        wb = openpyxl.load_workbook(fh, read_only=True, data_only=True)
        sheet_names = wb.sheetnames
        if not sheet_names:
            return []
        best_rows = []
        for idx in _ordered_sheet_indices(sheet_names):
            ws = wb[sheet_names[idx]]
            try:
                ws.reset_dimensions()
            except Exception:
                pass
            candidate = []
            for r_idx, r in enumerate(ws.iter_rows(values_only=True)):
                if r_idx >= max_rows:
                    break
                candidate.append(list(r))
            non_empty = sum(1 for r in candidate if _row_has_data(r))
            if non_empty > 1:
                return candidate
            if non_empty > 0 and not best_rows:
                best_rows = candidate
        return best_rows
    except Exception as e:
        print(f"Error inspecting Excel with openpyxl: {e}")
        return []
    finally:
        if wb:
            try:
                wb.close()
            except Exception:
                pass
        if fh:
            try:
                fh.close()
            except Exception:
                pass


def _read_html_table_rows(text, max_rows=200):
    parser = _HTMLTableRowExtractor(max_rows=max_rows)
    try:
        parser.feed(text)
        parser.close()
    except Exception:
        pass
    return parser.rows


def _read_xml_spreadsheet_rows(text, max_rows=200):
    rows = []
    try:
        root = ET.fromstring(text)
        for elem in root.iter():
            tag = elem.tag.split('}')[-1].lower()
            if tag == 'row':
                row_vals = []
                for cell in elem:
                    if cell.tag.split('}')[-1].lower() == 'cell':
                        val = ''.join(cell.itertext()).strip()
                        row_vals.append(val)
                if row_vals:
                    rows.append(row_vals)
                    if len(rows) >= max_rows:
                        break
    except Exception:
        return []
    return rows


def _detect_csv_delimiter(sample_text):
    for line in sample_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        counts = {d: stripped.count(d) for d in (',', '\t', ';', '|')}
        best_delim, best_count = max(counts.items(), key=lambda x: x[1])
        if best_count > 0:
            return best_delim
        break
    return ','


def _read_text_rows(excel_path, max_rows=200):
    try:
        with open(excel_path, 'rb') as f:
            head = f.read(4096)
    except Exception:
        return []

    if head.startswith((b'\xff\xfe', b'\xfe\xff')) or b'\x00' in head[:256]:
        encodings = ['utf-16', 'utf-8-sig', 'utf-8', 'cp1252', 'latin-1']
    else:
        encodings = ['utf-8-sig', 'utf-8', 'cp1252', 'latin-1']

    for enc in encodings:
        try:
            with open(excel_path, 'r', encoding=enc, errors='replace') as f:
                sample = f.read(8192)
                if not sample or not sample.strip():
                    continue
                sample_lower = sample.lstrip().lower()
                if sample_lower.startswith(('<html', '<!doctype', '<table')) or '<table' in sample_lower[:1024]:
                    f.seek(0)
                    html_rows = _read_html_table_rows(f.read(), max_rows=max_rows)
                    if html_rows:
                        return html_rows
                if sample_lower.startswith('<?xml') or '<workbook' in sample_lower[:1024]:
                    f.seek(0)
                    xml_rows = _read_xml_spreadsheet_rows(f.read(), max_rows=max_rows)
                    if xml_rows:
                        return xml_rows

                f.seek(0)
                delimiter = _detect_csv_delimiter(sample)
                reader = csv.reader(f, delimiter=delimiter)
                rows = []
                for idx, r in enumerate(reader):
                    if idx >= max_rows:
                        break
                    rows.append(r)
                if rows:
                    return rows
        except Exception:
            continue
    return []


def _read_tax_report_rows(excel_path, max_rows=200):
    """
    Reads leading rows from a tax report using magic-byte detection with
    graceful fallbacks for mismatched extensions (e.g. .xls saved as .csv,
    HTML/XML saved as .xls, or .xlsx saved as .xls).
    """
    is_ole2_xls = False
    is_zip_xlsx = False
    try:
        with open(excel_path, 'rb') as f:
            sig = f.read(8)
            if sig.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
                is_ole2_xls = True
            elif sig.startswith(b'PK'):
                is_zip_xlsx = True
    except Exception:
        pass

    lower_path = excel_path.lower()
    if is_ole2_xls:
        readers = [_read_xls_rows]
    elif is_zip_xlsx:
        readers = [_read_xlsx_rows]
    elif lower_path.endswith('.xls'):
        readers = [_read_xls_rows, _read_xlsx_rows, _read_text_rows]
    elif lower_path.endswith('.xlsx'):
        readers = [_read_xlsx_rows, _read_xls_rows, _read_text_rows]
    else:
        readers = [_read_text_rows, _read_xls_rows, _read_xlsx_rows]

    best_rows = []
    for reader in readers:
        rows = reader(excel_path, max_rows=max_rows)
        non_empty = sum(1 for r in rows if _row_has_data(r))
        if non_empty > 1:
            return rows
        if non_empty > 0 and not best_rows:
            best_rows = rows
    return best_rows


def _is_header_row(row):
    upper_cells = [str(c).strip().upper() for c in row if c is not None and str(c).strip()]
    if not upper_cells:
        return False
    header_keywords = (
        'COMPANY NAME', 'EE INVOICE', 'INVOICE NO', 'INVOICE NUMBER',
        'SELLER GST', 'SUBORDER', 'ORDER STATUS', 'MP NAME', 'PARTY NAME'
    )
    hits = sum(1 for cell in upper_cells if any(kw in cell for kw in header_keywords))
    return hits >= 2


def _find_header_and_columns(rows):
    """
    Locates the header row within the first 15 rows and resolves:
    - invoice-number column (default 7 / G)
    - company-name column (default 1 / A)
    - credit-note column (optional, e.g. 'Credit Note ID')
    - invoice-status column (optional, e.g. 'Invoice Status')
    - return-date column (optional, e.g. 'Return Date')
    Returns dict with data_start_idx and 1-indexed column indices.
    """
    cols = {
        'data_start_idx': 0,
        'g_col_idx': 7,
        'a_col_idx': 1,
        'cn_col_idx': None,
        'inv_status_col_idx': None,
        'ret_date_col_idx': None,
    }

    header_idx = None
    for idx, row in enumerate(rows[:15]):
        if _is_header_row(row):
            header_idx = idx
            break

    if header_idx is None:
        return cols

    cols['data_start_idx'] = header_idx + 1
    header_cells = [str(c).strip() if c is not None else '' for c in rows[header_idx]]
    g_prio = 0
    a_prio = 0
    cn_prio = 0
    for idx, col_val in enumerate(header_cells):
        col_str = col_val.upper()
        if not col_str:
            continue

        if 'EE INVOICE' in col_str and g_prio < 3:
            cols['g_col_idx'] = idx + 1
            g_prio = 3
        elif ('INVOICE NO' in col_str or 'INVOICE NUMBER' in col_str or 'INV NO' in col_str) and g_prio < 2:
            if not any(excl in col_str for excl in ('STATUS', 'DATE', 'AMOUNT', 'ERP')):
                cols['g_col_idx'] = idx + 1
                g_prio = 2

        if ('COMPANY NAME' in col_str or 'PARTY CODE' in col_str or 'VENDOR CODE' in col_str) and a_prio < 3:
            cols['a_col_idx'] = idx + 1
            a_prio = 3
        elif ('COMPANY' in col_str or 'PARTY NAME' in col_str or col_str == 'PARTY' or 'SELLER NAME' in col_str or 'VENDOR NAME' in col_str) and a_prio < 2:
            cols['a_col_idx'] = idx + 1
            a_prio = 2

        if ('CREDIT NOTE ID' in col_str or 'CREDITNOTE ID' in col_str) and cn_prio < 3:
            cols['cn_col_idx'] = idx + 1
            cn_prio = 3
        elif ('CREDIT NOTE' in col_str or 'CREDITNOTE' in col_str or col_str == 'CN NO') and cn_prio < 2:
            if not any(excl in col_str for excl in ('DATE', 'ACK', 'AMOUNT')):
                cols['cn_col_idx'] = idx + 1
                cn_prio = 2

        if col_str == 'INVOICE STATUS' and cols['inv_status_col_idx'] is None:
            cols['inv_status_col_idx'] = idx + 1
        elif col_str == 'RETURN DATE' and cols['ret_date_col_idx'] is None:
            cols['ret_date_col_idx'] = idx + 1

    return cols


def _extract_code_from_company(val_a):
    if not val_a:
        return None
    m_comp = re.search(r'^([A-Za-z0-9]+)\s*[-_.]', val_a)
    if m_comp:
        return m_comp.group(1).strip()
    m_space = re.search(r'^(\d+)\s+[A-Za-z]', val_a)
    if m_space:
        return m_space.group(1).strip()
    return None


def _get_cell(row, col_idx):
    if not col_idx or len(row) < col_idx:
        return ''
    val = row[col_idx - 1]
    return str(val).strip() if val is not None else ''


def inspect_tax_report(excel_path, platform, fallback_report_type='SALE'):
    """
    Reads the tax report file once and returns (party_code, detected_report_type).
    - Checks Credit Note ID (e.g. AJ27SCN292-123 -> 292) and EE Invoice No (AJ27S292-1 -> 292),
      preferring numeric codes before falling back to alphanumeric / Company Name prefix.
    - Auto-detects RETURN vs SALE from Invoice Status, Credit Note ID, and Return Date.
    """
    platform = normalize_platform(platform)
    fallback_rt = normalize_report_type(fallback_report_type)

    rows = _read_tax_report_rows(excel_path, max_rows=200)
    if not rows:
        return 'NO DATA', fallback_rt

    cols = _find_header_and_columns(rows)
    data_rows = rows[cols['data_start_idx']:]

    if not any(_row_has_data(r) for r in data_rows):
        return 'NO DATA', fallback_rt

    cn_pattern = re.compile(r'(?:MY|AJ|FK)\d*(?:SCN|CN)([A-Za-z0-9]+)-', re.IGNORECASE)
    inv_pattern = re.compile(r'(?:MY|AJ|FK)\d*S([A-Za-z0-9]+)-', re.IGNORECASE)

    detected_rt = None
    numeric_code = None
    alpha_fallback = None

    for row in data_rows:
        if not _row_has_data(row):
            continue

        val_g = _get_cell(row, cols['g_col_idx'])
        val_a = _get_cell(row, cols['a_col_idx'])
        val_cn = _get_cell(row, cols['cn_col_idx'])
        val_inv_st = _get_cell(row, cols['inv_status_col_idx']).upper()
        val_ret_dt = _get_cell(row, cols['ret_date_col_idx'])

        # Auto-detect RETURN vs SALE
        if detected_rt is None:
            if val_inv_st in ('RETURN', 'RETURNED', 'CREDIT NOTE') or val_cn or val_ret_dt:
                detected_rt = 'RETURN'
            elif val_inv_st.startswith('SOLD'):
                detected_rt = 'SALE'

        # Priority 1: Credit Note ID (e.g. AJ27SCN292-123 -> 292)
        if val_cn:
            m_cn = cn_pattern.search(val_cn)
            if m_cn:
                cand = m_cn.group(1).strip()
                if cand.isdigit():
                    numeric_code = cand
                    break
                if not alpha_fallback:
                    alpha_fallback = _extract_code_from_company(val_a) or cand

        # Priority 2: EE Invoice No (prefer numeric e.g. AJ27S292-1 -> 292)
        if val_g:
            m_std = inv_pattern.search(val_g)
            if m_std:
                cand = m_std.group(1).strip()
                if cand.isdigit():
                    numeric_code = cand
                    break
                if not alpha_fallback:
                    alpha_fallback = _extract_code_from_company(val_a) or cand

            m_generic = re.search(r'S(\d+)-', val_g, re.IGNORECASE)
            if m_generic:
                numeric_code = m_generic.group(1).strip()
                break

        # Priority 3: Company Name fallback (saved if no numeric code found in scanned rows)
        if not alpha_fallback and val_a:
            comp_code = _extract_code_from_company(val_a)
            if comp_code:
                alpha_fallback = comp_code

        # Priority 4: Scan all cells in the row for CN / Invoice patterns
        if not numeric_code:
            for cell in row:
                if cell is None:
                    continue
                c_str = str(cell).strip()
                m_any_cn = cn_pattern.search(c_str)
                if m_any_cn:
                    cand = m_any_cn.group(1).strip()
                    if cand.isdigit():
                        numeric_code = cand
                        break
                    if not alpha_fallback:
                        alpha_fallback = _extract_code_from_company(val_a) or cand
                m_any = inv_pattern.search(c_str)
                if m_any:
                    cand = m_any.group(1).strip()
                    if cand.isdigit():
                        numeric_code = cand
                        break
                    if not alpha_fallback:
                        alpha_fallback = _extract_code_from_company(val_a) or cand
            if numeric_code:
                break

    party_code = numeric_code or alpha_fallback

    # Fallback to filename ONLY if a valid short party code prefix is present (e.g. 198-TaxReport...)
    if not party_code or party_code == 'UNKNOWN':
        fname = os.path.basename(excel_path)
        m_fn = re.match(r'^([A-Za-z0-9]{1,6})[-_]', fname)
        if m_fn and not m_fn.group(1).upper().startswith('TAXREPORT'):
            party_code = m_fn.group(1)
        else:
            party_code = 'NO DATA'

    # If code is long random digits (>7 digits like export IDs / timestamps), it's NO DATA
    if str(party_code).isdigit() and len(str(party_code)) > 7:
        party_code = 'NO DATA'

    return str(party_code).strip(), (detected_rt or fallback_rt)


def extract_party_code(excel_path, platform):
    """Returns extracted party code for a tax report file."""
    party_code, _ = inspect_tax_report(excel_path, platform)
    return party_code


def build_renamed_filename(original_filename, party_code, platform):
    """
    Builds the renamed filename: <base_name><party_code><platform_suffix>.xlsx
    Example: TaxReportData6a96a1b92f11b.xlsx + 139 + MYNTRA -> TaxReportData6a96a1b92f11b139M.xlsx
    """
    platform = normalize_platform(platform)
    suffix = PLATFORM_SUFFIX.get(platform, 'A')
    
    base_name, ext = os.path.splitext(original_filename)
    if not ext:
        ext = '.xlsx'

    # Clean any leading party prefixes (e.g. 198-TaxReportData... -> TaxReportData...)
    cleaned_base = re.sub(r'^\d+[\s_-]+', '', base_name)
    
    # Also strip any trailing party suffix if file was already renamed previously
    cleaned_base = re.sub(r'(\d+|NODATA|NO_DATA)[AMF]$', '', cleaned_base, flags=re.IGNORECASE)

    if party_code == 'NO DATA':
        renamed = f"{cleaned_base}NODATA{suffix}{ext}"
    else:
        renamed = f"{cleaned_base}{party_code}{suffix}{ext}"
    return renamed

# -------------------------------------------------------------------------
# Lifecycle: 3-Month Rolling Policy & Overwrite / Old Archive
# -------------------------------------------------------------------------

def _sort_months_oldest_first(months, plat_dir=None, manifest=None, rt='SALE', platform='AJIO'):
    """
    Sorts month names oldest -> newest using circular 12-month calendar clustering
    (handles year rollovers like oct, nov, dec, jan cleanly).
    """
    unique = []
    seen = set()
    for m in months:
        mn = normalize_month(m)
        if mn and mn not in seen:
            seen.add(mn)
            unique.append(mn)

    if len(unique) <= 1:
        return unique

    def _month_ts(m_name):
        ts = 0.0
        if plat_dir:
            p_path = os.path.join(plat_dir, m_name)
            if os.path.exists(p_path):
                try:
                    ts = max(ts, os.path.getmtime(p_path))
                except Exception:
                    pass
        if manifest:
            pref = f"{rt}/{platform}/{m_name}/"
            for k, v in manifest.items():
                if k.startswith(pref):
                    s_at = v.get('synced_at') or ''
                    if s_at:
                        try:
                            ts = max(ts, datetime.strptime(s_at[:19], '%Y-%m-%d %H:%M:%S').timestamp())
                        except Exception:
                            pass
        return ts

    valid = [m for m in unique if m in MONTH_ORDER]
    others = [m for m in unique if m not in MONTH_ORDER]
    others.sort(key=_month_ts)

    if len(valid) <= 1:
        return others + valid

    idxs = sorted(MONTH_ORDER.index(m) for m in valid)
    k = len(idxs)
    best_pos = 0
    best_score = (-1, 0.0)
    for pos in range(k):
        nxt_idx = idxs[(pos + 1) % k]
        gap = (nxt_idx - idxs[pos]) % 12
        nxt_month = MONTH_ORDER[nxt_idx]
        # Larger clockwise gap -> nxt_month is oldest; break ties using oldest timestamp
        score = (gap, -_month_ts(nxt_month))
        if score > best_score:
            best_score = score
            best_pos = pos

    ordered_valid = [MONTH_ORDER[idxs[(best_pos + 1 + offset) % k]] for offset in range(k)]
    return others + ordered_valid


def enforce_rolling_3_months(platform, report_type='SALE', current_month=None):
    """
    Ensures maximum 3 active month folders exist for a report_type + platform.
    If 4th month arrives, automatically deletes the oldest month folder
    from local storage, tax_sync_manifest.json, AND Google Drive (GAS / Drive API).
    """
    global _last_tax_drive_sync_ts
    rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    protected = normalize_month(current_month) if current_month else None
    plat_dir = os.path.join(TAX_STORAGE_DIR, rt, platform)

    manifest = load_sync_manifest()
    months_set = set()

    if os.path.exists(plat_dir):
        for d in os.listdir(plat_dir):
            if os.path.isdir(os.path.join(plat_dir, d)) and not d.startswith('.'):
                months_set.add(normalize_month(d))

    prefix = f"{rt}/{platform}/"
    for k in manifest.keys():
        if k.startswith(prefix):
            parts = k.split('/')
            if len(parts) >= 4 and parts[2]:
                months_set.add(normalize_month(parts[2]))

    if protected:
        months_set.add(protected)

    if len(months_set) <= 3:
        return []

    ordered_months = _sort_months_oldest_first(
        months_set, plat_dir=plat_dir, manifest=manifest, rt=rt, platform=platform
    )

    to_delete = []
    remaining_count = len(ordered_months)
    for cand in ordered_months:
        if remaining_count <= 3:
            break
        if protected and cand == protected:
            continue
        to_delete.append(cand)
        remaining_count -= 1

    if not to_delete:
        return []

    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()

    drive_plat_fid = None
    if not gas_url and gdrive.is_connected and gdrive.root_folder_id:
        drive_rt_fid = gdrive.get_or_create_folder(rt.title())
        if drive_rt_fid:
            drive_plat_fid = gdrive.get_or_create_folder(platform, drive_rt_fid)

    pruned_months = []
    for oldest_month in to_delete:
        oldest_path = os.path.join(plat_dir, oldest_month)
        if os.path.exists(oldest_path):
            try:
                safe_rmtree(oldest_path)
                print(f"Rolling cleanup: Deleted oldest local month folder '{oldest_month}' for {rt}/{platform}")
            except Exception as e:
                print(f"Error removing local folder {oldest_path}: {e}")

        remove_from_sync_manifest(platform, oldest_month, report_type=rt)

        # Delete in Google Drive as well (GAS Web App or Service Account API)
        if gas_url:
            try:
                gas_res = delete_all_in_gas(
                    gas_url, platform, oldest_month,
                    include_old=True, root_folder_id=root_id, report_type=rt
                )
                print(f"Rolling cleanup (GAS): Deleted Drive month '{oldest_month}' for {rt}/{platform} -> {gas_res}")
            except Exception as e:
                print(f"Error deleting GAS Drive month {oldest_month}: {e}")
        elif drive_plat_fid:
            try:
                month_fid = gdrive.get_or_create_folder(oldest_month, drive_plat_fid)
                if month_fid:
                    gdrive.empty_or_delete_folder(month_fid)
                    print(f"Rolling cleanup: Deleted Drive month folder '{oldest_month}' for {rt}/{platform}")
            except Exception as e:
                print(f"Error deleting Drive folder {oldest_month}: {e}")

        pruned_months.append(oldest_month)

    if pruned_months:
        _last_tax_drive_sync_ts = 0.0

    return pruned_months


def handle_file_save_and_archive(platform, month, target_filename, temp_src_path, party_code, report_type='SALE'):
    """
    Saves file into tax_reports/<SALE|RETURN>/<platform>/<month>/
    If a file for the same party already exists:
    - Moves older file to tax_reports/<SALE|RETURN>/<platform>/<month>/old/
    """
    rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    month = normalize_month(month)
    suffix = PLATFORM_SUFFIX.get(platform, 'A')

    month_dir = get_tax_month_dir(platform, month, report_type=rt)
    old_dir = os.path.join(month_dir, 'old')
    os.makedirs(month_dir, exist_ok=True)

    # Check for existing file with same party code in this month
    existing_files = [f for f in os.listdir(month_dir) if os.path.isfile(os.path.join(month_dir, f))]
    party_pattern = re.compile(rf'{re.escape(party_code)}{suffix}\.(xlsx|xls|csv)$', re.IGNORECASE) if (party_code and party_code != 'NO DATA') else None

    archived_file = None
    for ef in existing_files:
        if party_pattern and party_pattern.search(ef):
            # Found existing file for this party -> Move to old/
            os.makedirs(old_dir, exist_ok=True)
            src_existing = os.path.join(month_dir, ef)
            dst_archived = os.path.join(old_dir, ef)

            # Avoid collision in old/ by adding timestamp if needed
            if os.path.exists(dst_archived):
                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                bname, ext = os.path.splitext(ef)
                dst_archived = os.path.join(old_dir, f"{bname}_{timestamp}{ext}")

            try:
                shutil.move(src_existing, dst_archived)
                archived_file = ef
                print(f"Archived existing file for party {party_code} ({rt}): {ef} -> old/")
            except Exception as e:
                print(f"Error moving file to old/: {e}")

            # Remove active manifest key and mark archived file in old/
            remove_from_sync_manifest(platform, month, ef, is_old=False, report_type=rt)
            mark_file_unsynced(platform, month, os.path.basename(dst_archived), is_old=True, party_code=party_code, report_type=rt)

    # Now save the newly uploaded file into month_dir
    dest_path = os.path.join(month_dir, target_filename)
    shutil.copy2(temp_src_path, dest_path)

    # Mark newly uploaded file as pending sync (RED status) with its accurate party_code
    mark_file_unsynced(platform, month, target_filename, is_old=False, party_code=party_code, report_type=rt)

    # Enforce 3-month rolling policy for this report_type + platform (local + Google Drive)
    enforce_rolling_3_months(platform, report_type=rt, current_month=month)

    return {
        'filename': target_filename,
        'path': dest_path,
        'party_code': party_code,
        'report_type': rt,
        'platform': platform,
        'month': month,
        'archived_old': archived_file,
        'gdrive_id': None,
        'gdrive_synced': False,
        'is_synced': False
    }

# -------------------------------------------------------------------------
# Public API Methods
# -------------------------------------------------------------------------

def process_tax_upload(platform, month, file_storage_list, report_type='SALE'):
    """
    Main entrypoint when files are uploaded via API.
    Handles extraction, SALE/RETURN auto-detection, renaming, archiving, and Drive sync.
    """
    selected_rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    month = normalize_month(month)
    results = []
    errors = []

    temp_upload_dir = os.path.join(TAX_STORAGE_DIR, '_temp_uploads')
    os.makedirs(temp_upload_dir, exist_ok=True)

    for fs in file_storage_list:
        if not fs or fs.filename == '':
            continue

        raw_name = os.path.basename(fs.filename)
        if not (raw_name.lower().endswith('.xlsx') or raw_name.lower().endswith('.xls') or raw_name.lower().endswith('.csv')):
            errors.append(f"Skipped {raw_name}: Only Excel or CSV files (.xlsx, .xls, .csv) are supported.")
            continue

        temp_path = os.path.join(temp_upload_dir, f"temp_{datetime.now().strftime('%H%M%S%f')}_{raw_name}")
        try:
            fs.save(temp_path)

            # 1. Inspect Party Code + Detect SALE vs RETURN
            party_code, detected_rt = inspect_tax_report(temp_path, platform, fallback_report_type=selected_rt)
            final_rt = detected_rt or selected_rt

            # 2. Build Renamed Filename
            renamed_filename = build_renamed_filename(raw_name, party_code, platform)

            # 3. Save into SALE/RETURN Month Folder & Archive duplicate if present
            save_res = handle_file_save_and_archive(platform, month, renamed_filename, temp_path, party_code, report_type=final_rt)
            results.append({
                'original_filename': raw_name,
                'renamed_filename': renamed_filename,
                'party_code': party_code,
                'report_type': final_rt,
                'auto_routed': (final_rt != selected_rt),
                'platform': platform,
                'month': month,
                'archived_old': save_res.get('archived_old'),
                'gdrive_synced': save_res.get('gdrive_synced', False)
            })
        except Exception as e:
            errors.append(f"Failed to process {raw_name}: {str(e)}")
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    return {
        'success': len(results) > 0,
        'report_type': results[0]['report_type'] if results else selected_rt,
        'platform': platform,
        'month': month,
        'processed_count': len(results),
        'uploaded_count': len(results),
        'renamed_count': len(results),
        'results': results,
        'errors': errors,
        'gdrive_status': gdrive.get_status()
    }


_last_tax_drive_sync_ts = 0.0


def _infer_party_code_from_filename(filename):
    base, _ = os.path.splitext(str(filename or ''))
    m_tr = re.match(r'^TaxReportData[0-9a-f]{13}(.+)[AMF]$', base)
    if m_tr:
        code = m_tr.group(1).strip()
        return 'NO DATA' if code.upper() in ('NODATA', 'NO_DATA') else code
    m_end = re.search(r'(\d{1,6}|NODATA|NO_DATA)[AMF]$', base, re.IGNORECASE)
    if m_end:
        code = m_end.group(1).strip()
        return 'NO DATA' if code.upper() in ('NODATA', 'NO_DATA') else code
    return ''


def get_all_tax_data(sync_drive=True, force_drive_sync=False):
    """
    Returns full metadata tree across all platforms, months, and files.
    When Google Drive (GAS) is configured, keeps local/manifest state in two-way sync
    with Google Drive so deleted Drive files/folders disappear from the system immediately.
    """
    global _last_tax_drive_sync_ts
    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()

    if sync_drive and gas_url:
        bg_running = bool(_bg_sync_thread and _bg_sync_thread.is_alive())
        now_ts = time.time()
        if not bg_running and (force_drive_sync or (now_ts - _last_tax_drive_sync_ts >= 10.0)):
            sync_with_google_drive()
            _last_tax_drive_sync_ts = time.time()

    status = gdrive.get_status()
    if gas_url:
        status['gas_configured'] = True
        status['gas_url'] = gas_url
        status['connected'] = True
        status['message'] = 'Google Apps Script Drive Sync Active'

    out = {
        'report_types': {},
        'platforms': {},
        'gdrive_status': status,
        'available_months': MONTH_ORDER
    }

    manifest = load_sync_manifest()
    manifest_changed = False

    def _collect_platform_data(rt, p):
        p_dir = os.path.join(TAX_STORAGE_DIR, rt, p)
        months_data = {}

        if os.path.exists(p_dir):
            month_folders = [d for d in os.listdir(p_dir) if os.path.isdir(os.path.join(p_dir, d))]
            month_folders.sort(key=lambda m: os.path.getmtime(os.path.join(p_dir, m)), reverse=True)

            for m in month_folders:
                m_path = os.path.join(p_dir, m)
                active_files = []
                old_files = []

                for entry in os.listdir(m_path):
                    fpath = os.path.join(m_path, entry)
                    if os.path.isfile(fpath) and not entry.startswith('.'):
                        sz = os.path.getsize(fpath)
                        mtime = os.path.getmtime(fpath)

                        sync_key = get_file_sync_key(p, m, entry, is_old=False, report_type=rt)
                        s_info = manifest.get(sync_key, {})
                        is_sync = bool(s_info.get('synced', False))

                        pcode = s_info.get('party_code')
                        if not pcode or pcode in ['UNKNOWN', 'NO DATA', 'NODATA'] or (isinstance(pcode, str) and len(pcode) > 7 and pcode.isdigit()):
                            try:
                                pcode = extract_party_code(fpath, p)
                                if pcode:
                                    s_info['party_code'] = pcode
                                    manifest[sync_key] = s_info
                                    manifest_changed = True
                            except Exception:
                                pcode = 'NO DATA'

                        if not pcode or (isinstance(pcode, str) and len(pcode) > 7 and pcode.isdigit()):
                            pcode = 'NO DATA'

                        active_files.append({
                            'filename': entry,
                            'party_code': pcode,
                            'report_type': rt,
                            'size': sz,
                            'size_str': f"{sz / 1024:.1f} KB" if sz < 1048576 else f"{sz / 1048576:.2f} MB",
                            'updated_at': datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M'),
                            'download_url': f"/api/tax/download/{rt}/{p}/{m}/{entry}",
                            'is_synced': is_sync,
                            'synced_at': s_info.get('synced_at'),
                            'drive_file_id': s_info.get('drive_file_id')
                        })

                old_dir = os.path.join(m_path, 'old')
                if os.path.exists(old_dir):
                    for entry in os.listdir(old_dir):
                        fpath = os.path.join(old_dir, entry)
                        if os.path.isfile(fpath) and not entry.startswith('.'):
                            sz = os.path.getsize(fpath)
                            mtime = os.path.getmtime(fpath)
                            sync_key = get_file_sync_key(p, m, entry, is_old=True, report_type=rt)
                            s_info = manifest.get(sync_key, {})
                            is_sync = bool(s_info.get('synced', False))
                            pcode = s_info.get('party_code')
                            if not pcode or pcode in ['UNKNOWN', 'NO DATA', 'NODATA'] or (isinstance(pcode, str) and len(pcode) > 7 and pcode.isdigit()):
                                try:
                                    pcode = extract_party_code(fpath, p)
                                    if pcode:
                                        s_info['party_code'] = pcode
                                        manifest[sync_key] = s_info
                                        manifest_changed = True
                                except Exception:
                                    pcode = 'NO DATA'

                            if not pcode or (isinstance(pcode, str) and len(pcode) > 7 and pcode.isdigit()):
                                pcode = 'NO DATA'

                            old_files.append({
                                'filename': entry,
                                'party_code': pcode,
                                'report_type': rt,
                                'size': sz,
                                'size_str': f"{sz / 1024:.1f} KB",
                                'archived_at': datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M'),
                                'download_url': f"/api/tax/download/{rt}/{p}/{m}/old/{entry}",
                                'is_synced': is_sync,
                                'synced_at': s_info.get('synced_at'),
                                'drive_file_id': s_info.get('drive_file_id')
                            })

                synced_cnt = sum(1 for f in active_files if f['is_synced'])
                unsynced_cnt = len(active_files) - synced_cnt

                if len(active_files) == 0 and len(old_files) == 0:
                    safe_rmtree(m_path)
                    continue

                months_data[m] = {
                    'month': m,
                    'files_count': len(active_files),
                    'old_files_count': len(old_files),
                    'synced_count': synced_cnt,
                    'unsynced_count': unsynced_cnt,
                    'files': sorted(active_files, key=lambda x: x['filename']),
                    'old_files': sorted(old_files, key=lambda x: x['filename'])
                }

        # Merge files recorded in manifest (synced to Google Drive)
        for sync_key, s_info in manifest.items():
            parsed = _parse_sync_key(sync_key)
            if not parsed:
                continue
            k_rt, plat, m, is_old, entry = parsed
            if k_rt != rt or plat != p:
                continue

            if m not in months_data:
                months_data[m] = {
                    'month': m,
                    'files_count': 0,
                    'old_files_count': 0,
                    'synced_count': 0,
                    'unsynced_count': 0,
                    'files': [],
                    'old_files': []
                }

            target_list = months_data[m]['old_files'] if is_old else months_data[m]['files']
            already_present = any(f['filename'] == entry for f in target_list)
            if not already_present:
                sz = s_info.get('size', 0)
                sz_str = s_info.get('size_str') or (f"{sz / 1024:.1f} KB" if sz > 0 else "Drive Sync")
                record = {
                    'filename': entry,
                    'party_code': s_info.get('party_code') or _infer_party_code_from_filename(entry) or 'NO DATA',
                    'report_type': rt,
                    'size': sz,
                    'size_str': sz_str,
                    'updated_at': s_info.get('synced_at') or 'Synced in Drive',
                    'download_url': f"/api/tax/download/{rt}/{p}/{m}/{'old/' if is_old else ''}{entry}",
                    'is_synced': bool(s_info.get('synced', True)),
                    'synced_at': s_info.get('synced_at'),
                    'drive_file_id': s_info.get('drive_file_id')
                }
                target_list.append(record)
                if not is_old:
                    months_data[m]['files_count'] = len(months_data[m]['files'])
                    if record['is_synced']:
                        months_data[m]['synced_count'] += 1
                    else:
                        months_data[m]['unsynced_count'] += 1
                else:
                    months_data[m]['old_files_count'] = len(months_data[m]['old_files'])

        for m, m_obj in months_data.items():
            m_obj['files'].sort(key=lambda x: x['filename'])
            m_obj['old_files'].sort(key=lambda x: x['filename'])

        return {
            'platform': p,
            'months': months_data,
            'active_months_count': len(months_data)
        }

    for rt in VALID_REPORT_TYPES:
        rt_platforms = {}
        total_files = 0
        for p in VALID_PLATFORMS:
            pdata = _collect_platform_data(rt, p)
            rt_platforms[p] = pdata
            total_files += sum(m['files_count'] for m in pdata['months'].values())
        out['report_types'][rt] = {
            'report_type': rt,
            'platforms': rt_platforms,
            'total_files': total_files
        }

    # Keep top-level 'platforms' pointing to SALE for backward compatibility
    out['platforms'] = out['report_types']['SALE']['platforms']

    if manifest_changed:
        save_sync_manifest(manifest)

    return out


def rename_tax_file(platform, month, old_filename, new_filename, report_type='SALE'):
    """
    Renames a file locally and in Google Drive. Always preserves original file extension.
    """
    rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    month = normalize_month(month)

    old_base, old_ext = os.path.splitext(old_filename)
    new_base, new_ext = os.path.splitext(new_filename)

    # Strictly preserve the original extension!
    new_filename = f"{new_base}{old_ext}"

    month_dir = get_tax_month_dir(platform, month, report_type=rt)
    src = os.path.join(month_dir, old_filename)
    dst = os.path.join(month_dir, new_filename)

    if not os.path.exists(src):
        return {'success': False, 'error': f"File not found: {old_filename}"}

    if os.path.exists(dst) and src.lower() != dst.lower():
        return {'success': False, 'error': f"A file with name '{new_filename}' already exists."}

    try:
        os.rename(src, dst)
        rename_in_sync_manifest(platform, month, old_filename, new_filename, report_type=rt)
    except Exception as e:
        return {'success': False, 'error': f"Rename error: {str(e)}"}

    # Sync rename in Drive (via GAS or Drive API)
    drive_synced = False
    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()

    if gas_url:
        res = rename_in_gas(gas_url, platform, month, old_filename, new_filename, root_id, report_type=rt)
        drive_synced = bool(res.get('success'))
    elif gdrive.is_connected and gdrive.root_folder_id:
        rt_fid = gdrive.get_or_create_folder(rt.title())
        plat_fid = gdrive.get_or_create_folder(platform, rt_fid) if rt_fid else None
        if plat_fid:
            month_fid = gdrive.get_or_create_folder(month, plat_fid)
            if month_fid:
                drive_synced = gdrive.rename_file(old_filename, new_filename, month_fid)

    return {
        'success': True,
        'report_type': rt,
        'old_filename': old_filename,
        'new_filename': new_filename,
        'gdrive_synced': drive_synced
    }


def delete_tax_file(platform, month, filename, is_old=False, report_type='SALE'):
    """
    Deletes a file locally (if present), removes from manifest, and deletes from Google Drive.
    """
    global _last_tax_drive_sync_ts
    rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    month = normalize_month(month)

    month_dir = get_tax_month_dir(platform, month, report_type=rt)
    target_dir = os.path.join(month_dir, 'old') if is_old else month_dir
    file_path = os.path.join(target_dir, filename)

    manifest = load_sync_manifest()
    sync_key = get_file_sync_key(platform, month, filename, is_old=is_old, report_type=rt)
    s_info = manifest.get(sync_key, {})
    existed_locally = os.path.exists(file_path)
    existed_in_manifest = sync_key in manifest
    had_drive_copy = (not existed_in_manifest) or bool(s_info.get('synced')) or bool(s_info.get('drive_file_id'))

    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()
    has_drive = bool(gas_url or (gdrive.is_connected and gdrive.root_folder_id))

    if not existed_locally and not existed_in_manifest and not has_drive:
        return {'success': False, 'error': f"File not found: {filename}"}

    try:
        if existed_locally:
            os.remove(file_path)
        if existed_in_manifest:
            remove_from_sync_manifest(platform, month, filename, is_old=is_old, report_type=rt)

        # If month/old is now completely empty locally, remove empty folders
        old_dir = os.path.join(month_dir, 'old')
        if os.path.exists(old_dir):
            rem_old_only = [f for f in os.listdir(old_dir) if os.path.isfile(os.path.join(old_dir, f)) and not f.startswith('.')]
            if len(rem_old_only) == 0:
                safe_rmtree(old_dir)
        if os.path.exists(month_dir):
            rem_active = [f for f in os.listdir(month_dir) if os.path.isfile(os.path.join(month_dir, f)) and not f.startswith('.')]
            rem_old = [f for f in os.listdir(old_dir) if os.path.isfile(os.path.join(old_dir, f)) and not f.startswith('.')] if os.path.exists(old_dir) else []
            if len(rem_active) == 0 and len(rem_old) == 0:
                safe_rmtree(month_dir)
    except Exception as e:
        return {'success': False, 'error': f"Delete error: {str(e)}"}

    # Skip slow Drive API call if file was never synced to Drive
    drive_deleted = False
    if had_drive_copy:
        if gas_url:
            res = delete_in_gas(gas_url, platform, month, filename, is_old, root_id, report_type=rt)
            drive_deleted = bool(res.get('success'))
        elif gdrive.is_connected and gdrive.root_folder_id:
            rt_fid = gdrive.get_or_create_folder(rt.title())
            plat_fid = gdrive.get_or_create_folder(platform, rt_fid) if rt_fid else None
            if plat_fid:
                month_fid = gdrive.get_or_create_folder(month, plat_fid)
                if month_fid:
                    target_fid = gdrive.get_or_create_folder('old', month_fid) if is_old else month_fid
                    drive_deleted = gdrive.delete_file(filename, target_fid)

    _last_tax_drive_sync_ts = 0.0
    return {
        'success': True,
        'report_type': rt,
        'filename': filename,
        'gdrive_deleted': drive_deleted,
        'skipped_drive': not had_drive_copy
    }


def delete_tax_files_bulk(items):
    """
    Bulk-deletes multiple tax files cleanly.
    - Local + manifest removals are applied in one atomic manifest write.
    - Unsynced local files (never uploaded to Drive) skip GAS HTTP calls for instant deletion.
    - Files present on Drive are deleted concurrently via ThreadPoolExecutor.
    """
    global _last_tax_drive_sync_ts
    import concurrent.futures

    if not items or not isinstance(items, list):
        return {'success': False, 'error': 'No files selected for deletion'}

    manifest = load_sync_manifest()
    manifest_changed = False
    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()

    deleted_count = 0
    drive_targets = []
    touched_months = set()
    errors = []

    for raw in items:
        if not isinstance(raw, dict):
            continue
        rt = normalize_report_type(raw.get('report_type', 'SALE'))
        platform = normalize_platform(raw.get('platform', 'AJIO'))
        month = normalize_month(raw.get('month', ''))
        filename = str(raw.get('filename', '')).strip()
        is_old = bool(raw.get('is_old', False))
        if not filename:
            continue

        month_dir = get_tax_month_dir(platform, month, report_type=rt)
        target_dir = os.path.join(month_dir, 'old') if is_old else month_dir
        file_path = os.path.join(target_dir, filename)
        sync_key = get_file_sync_key(platform, month, filename, is_old=is_old, report_type=rt)

        s_info = manifest.get(sync_key)
        existed_in_manifest = s_info is not None
        had_drive_copy = (
            (s_info is None and bool(raw.get('is_synced', True)))
            or bool((s_info or {}).get('synced'))
            or bool((s_info or {}).get('drive_file_id'))
        )

        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception as e:
                errors.append(f"{filename}: {e}")
                continue

        if existed_in_manifest:
            manifest.pop(sync_key, None)
            manifest_changed = True

        touched_months.add((rt, platform, month))
        deleted_count += 1

        if had_drive_copy and (gas_url or (gdrive.is_connected and gdrive.root_folder_id)):
            drive_targets.append((rt, platform, month, filename, is_old))

    if manifest_changed:
        save_sync_manifest(manifest)

    for rt, platform, month in touched_months:
        month_dir = get_tax_month_dir(platform, month, report_type=rt)
        old_dir = os.path.join(month_dir, 'old')
        if os.path.exists(old_dir):
            rem_old_only = [f for f in os.listdir(old_dir) if os.path.isfile(os.path.join(old_dir, f)) and not f.startswith('.')]
            if len(rem_old_only) == 0:
                safe_rmtree(old_dir)
        if os.path.exists(month_dir):
            rem_active = [f for f in os.listdir(month_dir) if os.path.isfile(os.path.join(month_dir, f)) and not f.startswith('.')]
            rem_old = [f for f in os.listdir(old_dir) if os.path.isfile(os.path.join(old_dir, f)) and not f.startswith('.')] if os.path.exists(old_dir) else []
            if len(rem_active) == 0 and len(rem_old) == 0:
                safe_rmtree(month_dir)

    drive_deleted_count = 0
    if drive_targets:
        def _del_drive_one(t):
            d_rt, d_plat, d_month, d_fn, d_old = t
            if gas_url:
                res = delete_in_gas(gas_url, d_plat, d_month, d_fn, d_old, root_id, report_type=d_rt)
                return bool(res.get('success'))
            if gdrive.is_connected and gdrive.root_folder_id:
                rt_fid = gdrive.get_or_create_folder(d_rt.title())
                plat_fid = gdrive.get_or_create_folder(d_plat, rt_fid) if rt_fid else None
                month_fid = gdrive.get_or_create_folder(d_month, plat_fid) if plat_fid else None
                target_fid = gdrive.get_or_create_folder('old', month_fid) if (month_fid and d_old) else month_fid
                if target_fid:
                    return bool(gdrive.delete_file(d_fn, target_fid))
            return False

        workers = min(5, len(drive_targets))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for ok in pool.map(_del_drive_one, drive_targets):
                if ok:
                    drive_deleted_count += 1

    _last_tax_drive_sync_ts = 0.0
    return {
        'success': True,
        'deleted_count': deleted_count,
        'drive_deleted_count': drive_deleted_count,
        'skipped_drive_count': deleted_count - len(drive_targets),
        'errors': errors
    }


def delete_all_tax_files(platform, month, include_old=True, report_type='SALE'):
    """
    Deletes all files in a report_type + platform's month folder locally, from manifest, and in Google Drive.
    """
    global _last_tax_drive_sync_ts
    rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    month = normalize_month(month)
    month_dir = get_tax_month_dir(platform, month, report_type=rt)

    manifest = load_sync_manifest()
    prefix = f"{rt}/{platform}/{month}/"
    manifest_keys = [k for k in manifest.keys() if k.startswith(prefix)]

    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()
    has_drive = bool(gas_url or (gdrive.is_connected and gdrive.root_folder_id))

    if not os.path.exists(month_dir) and not manifest_keys and not has_drive:
        return {'success': False, 'error': f"Directory not found for {rt}/{platform}/{month}"}

    active_files = []
    old_files = []
    if os.path.exists(month_dir):
        active_files = [f for f in os.listdir(month_dir) if os.path.isfile(os.path.join(month_dir, f)) and not f.startswith('.')]
        old_dir = os.path.join(month_dir, 'old')
        if include_old and os.path.exists(old_dir):
            old_files = [f for f in os.listdir(old_dir) if os.path.isfile(os.path.join(old_dir, f)) and not f.startswith('.')]

    local_deleted = 0
    for f in active_files:
        try:
            os.remove(os.path.join(month_dir, f))
            local_deleted += 1
        except Exception as e:
            print(f"Error removing {f}: {e}")

    old_dir = os.path.join(month_dir, 'old')
    for f in old_files:
        try:
            os.remove(os.path.join(old_dir, f))
            local_deleted += 1
        except Exception as e:
            print(f"Error removing old {f}: {e}")

    # Remove all tracking entries for this report_type, platform, and month
    remove_from_sync_manifest(platform, month, report_type=rt)
    if os.path.exists(month_dir):
        safe_rmtree(month_dir)

    # Google Drive deletion
    drive_deleted = False
    if gas_url:
        gas_res = delete_all_in_gas(gas_url, platform, month, include_old, root_id, report_type=rt)
        if gas_res.get('success'):
            drive_deleted = True
        elif 'Unknown action' in str(gas_res.get('error', '')):
            for f in active_files:
                delete_in_gas(gas_url, platform, month, f, is_old=False, root_folder_id=root_id, report_type=rt)
            for f in old_files:
                delete_in_gas(gas_url, platform, month, f, is_old=True, root_folder_id=root_id, report_type=rt)
            drive_deleted = True
    elif gdrive.is_connected and gdrive.root_folder_id:
        rt_fid = gdrive.get_or_create_folder(rt.title())
        plat_fid = gdrive.get_or_create_folder(platform, rt_fid) if rt_fid else None
        if plat_fid:
            month_fid = gdrive.get_or_create_folder(month, plat_fid)
            if month_fid:
                drive_deleted = gdrive.empty_or_delete_folder(month_fid)

    _last_tax_drive_sync_ts = 0.0
    return {
        'success': True,
        'report_type': rt,
        'platform': platform,
        'month': month,
        'deleted_count': max(local_deleted, len(manifest_keys)),
        'gdrive_deleted': drive_deleted
    }


def sync_single_tax_file(platform, month, filename, is_old=False, report_type='SALE'):
    """
    Syncs a single file to Google Drive via Google Apps Script Web App.
    """
    rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    month = normalize_month(month)
    month_dir = get_tax_month_dir(platform, month, report_type=rt)
    target_dir = os.path.join(month_dir, 'old') if is_old else month_dir
    fpath = os.path.join(target_dir, filename)

    if not os.path.exists(fpath):
        return {'success': False, 'error': f"File not found: {filename}"}

    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()

    if not gas_url:
        return {'success': False, 'error': 'Google Apps Script Web App URL is not configured yet. Paste URL in Drive Settings.'}

    manifest = load_sync_manifest()
    sync_key = get_file_sync_key(platform, month, filename, is_old=is_old, report_type=rt)
    pcode = manifest.get(sync_key, {}).get('party_code') or extract_party_code(fpath, platform)

    res = upload_to_gas(gas_url, fpath, filename, platform, month, pcode, root_id, report_type=rt)
    if res and res.get('success'):
        file_id = res.get('file_id', '')
        mark_file_synced(platform, month, filename, drive_file_id=file_id, is_old=is_old, party_code=pcode, report_type=rt)
        return {
            'success': True,
            'report_type': rt,
            'filename': filename,
            'is_synced': True,
            'file_id': file_id,
            'file_url': res.get('file_url', '')
        }
    else:
        return {'success': False, 'error': res.get('error', 'Sync failed') if res else 'No response from GAS'}


def sync_all_local_to_drive(platform=None, month=None, report_type=None):
    """
    Syncs all locally stored files into Google Drive via Google Apps Script.
    """
    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()
    if not gas_url:
        return {'success': False, 'error': 'Google Apps Script Web App URL is not configured yet. Paste your Web App URL in Drive Settings.'}

    manifest = load_sync_manifest()
    synced_count = 0
    errors = []

    rts = [normalize_report_type(report_type)] if report_type else VALID_REPORT_TYPES
    plats = [normalize_platform(platform)] if platform else VALID_PLATFORMS
    for rt in rts:
        for p in plats:
            p_dir = os.path.join(TAX_STORAGE_DIR, rt, p)
            if not os.path.exists(p_dir):
                continue
            m_list = [normalize_month(month)] if month else [d for d in os.listdir(p_dir) if os.path.isdir(os.path.join(p_dir, d))]
            for m in m_list:
                m_path = os.path.join(p_dir, m)
                if not os.path.exists(m_path):
                    continue
                for f in os.listdir(m_path):
                    fpath = os.path.join(m_path, f)
                    if os.path.isfile(fpath) and not f.startswith('.'):
                        sync_key = get_file_sync_key(p, m, f, is_old=False, report_type=rt)
                        pcode = manifest.get(sync_key, {}).get('party_code') or extract_party_code(fpath, p)
                        res = upload_to_gas(gas_url, fpath, f, p, m, pcode, root_id, report_type=rt)
                        if res and res.get('success'):
                            mark_file_synced(p, m, f, drive_file_id=res.get('file_id'), is_old=False, party_code=pcode, report_type=rt)
                            synced_count += 1
                        else:
                            errors.append(f"{f}: {res.get('error', 'Failed')}")

    return {
        'success': True,
        'synced_count': synced_count,
        'errors': errors
    }


def export_month_as_zip(platform, month, output_zip_path, report_type='SALE'):
    """
    Bundles all active files of a report_type + platform's month into a single downloadable .zip archive.
    If physical files are missing locally (e.g. on Render ephemeral disk), downloads them from Google Drive.
    """
    rt = normalize_report_type(report_type)
    platform = normalize_platform(platform)
    month = normalize_month(month)
    month_dir = get_tax_month_dir(platform, month, report_type=rt)

    manifest = load_sync_manifest()
    files_added = 0
    added_names = set()
    drive_downloads = []

    out_dir = os.path.dirname(output_zip_path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with zipfile.ZipFile(output_zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        # 1. Add any valid local files (purge any accidentally cached Drive HTML pages)
        if os.path.exists(month_dir):
            for fname in os.listdir(month_dir):
                fpath = os.path.join(month_dir, fname)
                if os.path.isfile(fpath) and not fname.startswith('.'):
                    if is_invalid_drive_html_file(fpath):
                        try:
                            os.remove(fpath)
                        except Exception:
                            pass
                        continue
                    zf.write(fpath, arcname=fname)
                    added_names.add(fname)
                    files_added += 1

        # 2. Collect files recorded in manifest (Google Drive) that aren't on local disk
        for sync_key, s_info in manifest.items():
            parsed = _parse_sync_key(sync_key)
            if not parsed:
                continue
            k_rt, k_p, k_m, is_old, fname = parsed
            if not is_old and k_rt == rt and k_p == platform and k_m == month:
                if fname not in added_names:
                    d_id = s_info.get('drive_file_id')
                    if d_id:
                        added_names.add(fname)
                        drive_downloads.append((fname, d_id))

        # 3. Download missing files from Google Drive via GAS/Drive API in parallel
        if drive_downloads:
            def _fetch_drive_file(item):
                fname, d_id = item
                content = fetch_tax_file_from_drive(d_id, timeout=45)
                return fname, content

            workers = min(5, len(drive_downloads))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                for fname, content in pool.map(_fetch_drive_file, drive_downloads):
                    if content is not None:
                        zf.writestr(fname, content)
                        cache_tax_file_bytes(os.path.join(month_dir, fname), content)
                        files_added += 1

    return files_added > 0


def sync_with_google_drive():
    """
    Two-way sync between Google Drive and local Tax Reports / manifest across SALE & RETURN:
    - If files or month folders were deleted in Google Drive, removes them from manifest & local disk.
    - If files exist in Google Drive (including after server sleep), restores them into manifest.
    - Preserves newly uploaded local files with pending_upload=True until synced.
    """
    cfg = load_tax_config()
    gas_url = (cfg.get('gas_url') or '').strip()
    root_id = (cfg.get('folder_id') or gdrive.root_folder_id or '').strip()
    if not gas_url:
        return {'success': False, 'error': 'Google Apps Script URL not configured'}

    try:
        payload = {
            'action': 'get_drive_structure',
            'root_folder_id': root_id
        }
        res = requests.post(gas_url, json=payload, timeout=25)
        data = res.json()
        if not data.get('success'):
            return {'success': False, 'error': data.get('error', 'Unknown response from GAS')}

        drive_report_types = data.get('report_types')
        if not drive_report_types:
            drive_report_types = {'SALE': {'platforms': data.get('platforms', {})}, 'RETURN': {'platforms': {}}}

        manifest = load_sync_manifest()
        manifest_changed = False
        changed = False

        # 1. Index all files currently alive in Google Drive across SALE & RETURN
        drive_files_map = {}
        for rt_raw, rt_obj in (drive_report_types or {}).items():
            rt = normalize_report_type(rt_raw)
            plats_obj = (rt_obj or {}).get('platforms', {}) if isinstance(rt_obj, dict) and 'platforms' in rt_obj else rt_obj
            for plat_raw, p_obj in (plats_obj or {}).items():
                p = normalize_platform(plat_raw)
                months_obj = (p_obj or {}).get('months', {})
                for m_raw, m_obj in months_obj.items():
                    m = normalize_month(m_raw)
                    for f_item in (m_obj or {}).get('files', []):
                        fname = f_item.get('name')
                        if fname:
                            key = get_file_sync_key(p, m, fname, is_old=False, report_type=rt)
                            drive_files_map[key] = f_item
                    for f_item in (m_obj or {}).get('old_files', []):
                        fname = f_item.get('name')
                        if fname:
                            key = get_file_sync_key(p, m, fname, is_old=True, report_type=rt)
                            drive_files_map[key] = f_item

        # 2. Remove manifest entries (and local copies) that are missing from Google Drive
        for sync_key, info in list(manifest.items()):
            if info.get('pending_upload') and not info.get('synced'):
                continue
            if sync_key not in drive_files_map:
                manifest.pop(sync_key, None)
                manifest_changed = True
                changed = True
                parsed = _parse_sync_key(sync_key)
                if parsed:
                    rt, p, m, is_old, fn = parsed
                    local_fp = os.path.join(get_tax_month_dir(p, m, report_type=rt), 'old', fn) if is_old else os.path.join(get_tax_month_dir(p, m, report_type=rt), fn)
                    if os.path.isfile(local_fp):
                        try:
                            os.remove(local_fp)
                        except Exception:
                            pass

        # 3. Clean local disk files not in Drive (unless pending_upload=True) and empty month folders
        for rt in VALID_REPORT_TYPES:
            for p in VALID_PLATFORMS:
                p_dir = os.path.join(TAX_STORAGE_DIR, rt, p)
                if not os.path.exists(p_dir):
                    continue
                for m in list(os.listdir(p_dir)):
                    m_path = os.path.join(p_dir, m)
                    if not os.path.isdir(m_path):
                        continue
                    for entry in list(os.listdir(m_path)):
                        fpath = os.path.join(m_path, entry)
                        if os.path.isfile(fpath) and not entry.startswith('.'):
                            skey = get_file_sync_key(p, m, entry, is_old=False, report_type=rt)
                            rec = manifest.get(skey, {})
                            if skey not in drive_files_map and not (rec.get('pending_upload') and not rec.get('synced')):
                                try:
                                    os.remove(fpath)
                                    changed = True
                                except Exception:
                                    pass
                    old_dir = os.path.join(m_path, 'old')
                    if os.path.isdir(old_dir):
                        for entry in list(os.listdir(old_dir)):
                            fpath = os.path.join(old_dir, entry)
                            if os.path.isfile(fpath) and not entry.startswith('.'):
                                skey = get_file_sync_key(p, m, entry, is_old=True, report_type=rt)
                                rec = manifest.get(skey, {})
                                if skey not in drive_files_map and not (rec.get('pending_upload') and not rec.get('synced')):
                                    try:
                                        os.remove(fpath)
                                        changed = True
                                    except Exception:
                                        pass
                    rem_active = [f for f in os.listdir(m_path) if os.path.isfile(os.path.join(m_path, f)) and not f.startswith('.')]
                    rem_old = [f for f in os.listdir(old_dir) if os.path.isfile(os.path.join(old_dir, f)) and not f.startswith('.')] if os.path.isdir(old_dir) else []
                    if len(rem_active) == 0 and len(rem_old) == 0:
                        safe_rmtree(m_path)

        # Clean up any legacy root platform folders (AJIO/MYNTRA/FLIPKART directly under TAX_STORAGE_DIR)
        for p in VALID_PLATFORMS:
            legacy_p_dir = os.path.join(TAX_STORAGE_DIR, p)
            if os.path.exists(legacy_p_dir):
                safe_rmtree(legacy_p_dir)
                changed = True

        # 4. Restore/update Drive files into manifest (sleep recovery / Drive-only files)
        for sync_key, f_item in drive_files_map.items():
            parsed = _parse_sync_key(sync_key)
            if not parsed:
                continue
            _, _, _, _, fname = parsed
            existing = manifest.get(sync_key, {})
            pcode = existing.get('party_code') or _infer_party_code_from_filename(fname)
            drive_id = f_item.get('id', '')
            drive_size = f_item.get('size', 0)
            if (not existing.get('synced') or existing.get('pending_upload')
                    or existing.get('drive_file_id') != drive_id
                    or (not existing.get('party_code') and pcode)):
                manifest[sync_key] = {
                    'synced': True,
                    'pending_upload': False,
                    'synced_at': existing.get('synced_at') or f_item.get('updated_at') or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    'drive_file_id': drive_id,
                    'party_code': pcode,
                    'size': drive_size
                }
                manifest_changed = True
                changed = True

        if manifest_changed:
            save_sync_manifest(manifest)

        return {'success': True, 'changed': changed, 'report_types': drive_report_types}
    except Exception as e:
        return {'success': False, 'error': str(e)}


# -------------------------------------------------------------------------
# Server-Side Background Google Drive Sync (Persistent Across Page Refreshes)
# -------------------------------------------------------------------------

def load_bg_sync_state():
    try:
        if os.path.exists(TAX_SYNC_STATE_PATH):
            with open(TAX_SYNC_STATE_PATH, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception as e:
        print(f"Error loading bg sync state: {e}")
    return {
        'is_running': False,
        'platform': '',
        'month': '',
        'total': 0,
        'current_index': 0,
        'completed': 0,
        'failed': 0,
        'percent': 0,
        'current_file': '',
        'current_platform': '',
        'status_text': 'Idle',
        'should_cancel': False
    }


def save_bg_sync_state(state):
    try:
        os.makedirs(TAX_STORAGE_DIR, exist_ok=True)
        tmp = TAX_SYNC_STATE_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f, indent=2)
        shutil.move(tmp, TAX_SYNC_STATE_PATH)
    except Exception as e:
        print(f"Error saving bg sync state: {e}")


def get_bg_sync_status():
    global _bg_sync_thread
    with _bg_sync_lock:
        state = load_bg_sync_state()
        if state.get('is_running'):
            if _bg_sync_thread and not _bg_sync_thread.is_alive():
                # Thread has finished
                state['is_running'] = False
                save_bg_sync_state(state)
        return state


def cancel_bg_sync():
    with _bg_sync_lock:
        state = load_bg_sync_state()
        state['should_cancel'] = True
        state['status_text'] = 'Cancelling sync...'
        save_bg_sync_state(state)
        return {'success': True, 'message': 'Sync cancellation requested'}


def start_bg_sync(platform, month, report_type='SALE'):
    global _bg_sync_thread
    with _bg_sync_lock:
        state = load_bg_sync_state()
        if state.get('is_running') and _bg_sync_thread and _bg_sync_thread.is_alive():
            return {
                'success': True,
                'message': 'Sync already running in background',
                'already_running': True,
                'state': state
            }

        rt = normalize_report_type(report_type)
        all_tax_data = get_all_tax_data(sync_drive=False)
        files_to_sync = []

        target_platforms = ['AJIO', 'MYNTRA', 'FLIPKART'] if str(platform).strip().upper() == 'ALL' else [normalize_platform(platform)]
        month_norm = normalize_month(month)

        rt_platforms = all_tax_data.get('report_types', {}).get(rt, {}).get('platforms', {})
        for p in target_platforms:
            p_data = rt_platforms.get(p, {})
            m_data = p_data.get('months', {}).get(month_norm, {})
            files = m_data.get('files', [])
            for f in files:
                files_to_sync.append({
                    'report_type': rt,
                    'platform': p,
                    'month': month_norm,
                    'filename': f['filename'],
                    'is_synced': bool(f.get('is_synced'))
                })

        pending_files = [f for f in files_to_sync if not f['is_synced']]
        queue = pending_files if pending_files else files_to_sync

        if not queue:
            return {'success': False, 'error': f"No files found to sync in {rt} / {month_norm.upper()}."}

        new_state = {
            'is_running': True,
            'report_type': rt,
            'platform': platform,
            'month': month_norm,
            'total': len(queue),
            'current_index': 0,
            'completed': 0,
            'failed': 0,
            'percent': 0,
            'current_file': queue[0]['filename'],
            'current_platform': queue[0]['platform'],
            'status_text': f"Starting {rt} sync (1 of {len(queue)})...",
            'should_cancel': False,
            'started_at': datetime.now().isoformat(),
            'updated_at': datetime.now().isoformat()
        }
        save_bg_sync_state(new_state)

        _bg_sync_thread = threading.Thread(
            target=_bg_sync_worker,
            args=(queue,),
            daemon=True
        )
        _bg_sync_thread.start()

        return {
            'success': True,
            'message': f"Started background sync for {len(queue)} {rt} file(s).",
            'state': new_state
        }


def _bg_sync_worker(queue):
    total = len(queue)
    for i, item in enumerate(queue):
        # Check cancellation
        state = load_bg_sync_state()
        if state.get('should_cancel'):
            state['is_running'] = False
            state['status_text'] = 'Sync cancelled by user.'
            state['updated_at'] = datetime.now().isoformat()
            save_bg_sync_state(state)
            return

        f_rt = item.get('report_type', 'SALE')
        f_plat = item['platform']
        f_month = item['month']
        f_name = item['filename']

        percent = int((i / total) * 100)
        state['current_index'] = i + 1
        state['current_file'] = f_name
        state['current_platform'] = f_plat
        state['percent'] = percent
        state['status_text'] = f"Syncing {f_rt} file {i + 1} of {total}..."
        state['updated_at'] = datetime.now().isoformat()
        save_bg_sync_state(state)

        try:
            res = sync_single_tax_file(f_plat, f_month, f_name, is_old=False, report_type=f_rt)
            state = load_bg_sync_state()
            if res and res.get('success'):
                state['completed'] = state.get('completed', 0) + 1
            else:
                state['failed'] = state.get('failed', 0) + 1
                print(f"Failed to sync {f_name}: {res.get('error') if res else 'Unknown error'}")
        except Exception as e:
            state = load_bg_sync_state()
            state['failed'] = state.get('failed', 0) + 1
            print(f"Exception syncing {f_name}: {e}")

        save_bg_sync_state(state)

    # Completed
    final_state = load_bg_sync_state()
    final_state['is_running'] = False
    final_state['percent'] = 100
    final_state['current_index'] = total
    final_state['status_text'] = f"All files synced! ({final_state.get('completed', 0)} completed, {final_state.get('failed', 0)} failed)"
    final_state['completed_at'] = datetime.now().isoformat()
    final_state['updated_at'] = datetime.now().isoformat()
    save_bg_sync_state(final_state)


# -------------------------------------------------------------------------
# Background Tax Report ZIP Builder (Progress + One-Time Download)
# -------------------------------------------------------------------------

_bg_zip_lock = threading.Lock()
_bg_zip_jobs = {}


def _cleanup_stale_bg_zip_jobs():
    """Removes temporary ZIP jobs older than 30 minutes."""
    now = time.time()
    stale_ids = []
    for jid, job in _bg_zip_jobs.items():
        if now - job.get('created_at', now) > 1800:
            stale_ids.append(jid)
    for jid in stale_ids:
        job = _bg_zip_jobs.pop(jid, None)
        if job and job.get('zip_path') and os.path.exists(job['zip_path']):
            try:
                os.remove(job['zip_path'])
            except Exception:
                pass


def start_bg_tax_zip(platform, month, report_type='SALE'):
    """
    Starts a background thread to bundle Tax Reports into a ZIP file.
    Supports single platform or 'ALL' platforms.
    """
    rt = normalize_report_type(report_type)
    raw_plat = (platform or 'AJIO').strip().upper()
    target_platforms = list(VALID_PLATFORMS) if raw_plat == 'ALL' else [normalize_platform(raw_plat)]
    m = normalize_month(month)

    manifest = load_sync_manifest()
    local_items = []
    drive_items = []
    seen_keys = set()

    for plat in target_platforms:
        month_dir = get_tax_month_dir(plat, m, report_type=rt)
        if os.path.exists(month_dir):
            for fname in os.listdir(month_dir):
                fpath = os.path.join(month_dir, fname)
                if os.path.isfile(fpath) and not fname.startswith('.'):
                    if is_invalid_drive_html_file(fpath):
                        try:
                            os.remove(fpath)
                        except Exception:
                            pass
                        continue
                    arcname = f"{plat}/{fname}" if raw_plat == 'ALL' else fname
                    seen_keys.add((plat, fname))
                    local_items.append((arcname, fpath, fname))

        for sync_key, s_info in manifest.items():
            parsed = _parse_sync_key(sync_key)
            if not parsed:
                continue
            k_rt, k_p, k_m, is_old, fname = parsed
            if not is_old and k_rt == rt and k_p == plat and k_m == m:
                if (plat, fname) not in seen_keys:
                    d_id = s_info.get('drive_file_id')
                    if d_id:
                        seen_keys.add((plat, fname))
                        arcname = f"{plat}/{fname}" if raw_plat == 'ALL' else fname
                        drive_items.append((arcname, d_id, fname, os.path.join(month_dir, fname)))

    total = len(local_items) + len(drive_items)
    if total == 0:
        return {'success': False, 'error': f"No files found for {rt} / {raw_plat} in {m.upper()}"}

    job_id = uuid.uuid4().hex[:12]
    os.makedirs(TAX_STORAGE_DIR, exist_ok=True)
    zip_filename = f"{rt}_{raw_plat}_{m.upper()}_TaxReports.zip"
    zip_path = os.path.join(TAX_STORAGE_DIR, f"_bg_{job_id}_{zip_filename}")

    with _bg_zip_lock:
        _cleanup_stale_bg_zip_jobs()
        _bg_zip_jobs[job_id] = {
            'job_id': job_id,
            'status': 'running',
            'report_type': rt,
            'platform': raw_plat,
            'month': m,
            'total': total,
            'completed': 0,
            'percent': 0,
            'current_file': 'Starting...',
            'zip_filename': zip_filename,
            'zip_path': zip_path,
            'error': None,
            'created_at': time.time()
        }

    def _worker():
        files_added = 0
        try:
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                for arcname, fpath, fname in local_items:
                    with _bg_zip_lock:
                        job = _bg_zip_jobs.get(job_id)
                        if not job or job['status'] == 'cancelled':
                            return
                        job['current_file'] = fname
                    zf.write(fpath, arcname=arcname)
                    files_added += 1
                    with _bg_zip_lock:
                        job = _bg_zip_jobs.get(job_id)
                        if job:
                            job['completed'] += 1
                            job['percent'] = int((job['completed'] / total) * 100)

                if drive_items:
                    def _fetch_one(item):
                        arcname, d_id, fname, cache_path = item
                        content = fetch_tax_file_from_drive(d_id, timeout=45)
                        return arcname, fname, cache_path, content

                    workers = min(5, len(drive_items))
                    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                        for arcname, fname, cache_path, content in pool.map(_fetch_one, drive_items):
                            with _bg_zip_lock:
                                job = _bg_zip_jobs.get(job_id)
                                if not job or job['status'] == 'cancelled':
                                    return
                                job['current_file'] = fname
                            if content is not None:
                                zf.writestr(arcname, content)
                                cache_tax_file_bytes(cache_path, content)
                                files_added += 1
                            with _bg_zip_lock:
                                job = _bg_zip_jobs.get(job_id)
                                if job:
                                    job['completed'] += 1
                                    job['percent'] = int((job['completed'] / total) * 100)

            with _bg_zip_lock:
                job = _bg_zip_jobs.get(job_id)
                if job and job['status'] != 'cancelled':
                    if files_added > 0 and os.path.exists(zip_path):
                        job['status'] = 'ready'
                        job['percent'] = 100
                        job['current_file'] = zip_filename
                    else:
                        job['status'] = 'error'
                        job['error'] = 'Failed to bundle files into ZIP'
        except Exception as e:
            with _bg_zip_lock:
                job = _bg_zip_jobs.get(job_id)
                if job:
                    job['status'] = 'error'
                    job['error'] = str(e)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    return {'success': True, 'job_id': job_id, 'total': total, 'zip_filename': zip_filename}


def get_bg_tax_zip_status(job_id):
    with _bg_zip_lock:
        job = _bg_zip_jobs.get(job_id)
        if not job:
            return {'success': False, 'error': 'Download job not found or expired'}
        return {
            'success': True,
            'job_id': job['job_id'],
            'status': job['status'],
            'report_type': job['report_type'],
            'platform': job['platform'],
            'month': job['month'],
            'total': job['total'],
            'completed': job['completed'],
            'percent': job['percent'],
            'current_file': job['current_file'],
            'zip_filename': job['zip_filename'],
            'error': job['error']
        }


def consume_bg_tax_zip(job_id):
    """
    Atomically marks a ready ZIP job as downloaded (one-time use) and returns (zip_path, zip_filename, error).
    """
    with _bg_zip_lock:
        job = _bg_zip_jobs.get(job_id)
        if not job:
            return None, None, 'Download job not found or expired'
        if job['status'] == 'downloaded':
            return None, None, 'This ZIP has already been downloaded (one-time link expired)'
        if job['status'] != 'ready':
            return None, None, f"ZIP is not ready yet (status: {job['status']})"
        zip_path = job.get('zip_path')
        zip_filename = job.get('zip_filename')
        if not zip_path or not os.path.exists(zip_path):
            job['status'] = 'error'
            return None, None, 'Generated ZIP file is missing'
        job['status'] = 'downloaded'
        job['downloaded_at'] = time.time()
        return zip_path, zip_filename, None


