import os
import io
import glob
import shutil
import time
import threading
from datetime import datetime
from flask import Flask, render_template, request, jsonify, send_file, after_this_request, redirect
from flask_cors import CORS
import openpyxl
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
import zip_processor
import tax_processor

app = Flask(__name__, static_folder='static', template_folder='templates')
app.config['TEMPLATES_AUTO_RELOAD'] = True
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0

@app.after_request
def add_no_cache_headers(response):
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

CORS(app, resources={r"/*": {"origins": "*"}}, expose_headers=["Content-Disposition"])
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(BASE_DIR, 'backups')
os.makedirs(BACKUP_DIR, exist_ok=True)

DETAILED_HEADERS = [
    'Vendor Code', 'Party Name', 'Invoice Range', 'Total Orders',
    'New', 'Cancelled', 'Shipped', 'Delivered', 'Ready to Ship',
    'PO Created', 'Others', 'Date Range', 'Warehouse', 'Processing Status'
]

MASTER_CACHE = {
    'files_mtime': {},
    'combined_data': None,
    'files_data': {}
}

def get_workspace_files():
    files = [os.path.basename(f) for f in glob.glob(os.path.join(BASE_DIR, '*.xlsx')) if not os.path.basename(f).startswith('~$')]
    return sorted(files)

def get_files_mtime_hash():
    files = get_workspace_files()
    mtimes = {}
    for f in files:
        p = os.path.join(BASE_DIR, f)
        try:
            mtimes[f] = os.path.getmtime(p)
        except:
            mtimes[f] = 0
    return mtimes

def create_backup(filename):
    src = os.path.join(BASE_DIR, filename)
    if os.path.exists(src):
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        name, ext = os.path.splitext(filename)
        backup_filename = f"{name}_backup_{timestamp}{ext}"
        dst = os.path.join(BACKUP_DIR, backup_filename)
        shutil.copy2(src, dst)
        return backup_filename
    return None

def parse_block_sheet(ws, sheet_name='', source_file='', force_platform=None):
    items = []
    raw_rows = list(ws.iter_rows(values_only=True))
    i = 0
    item_id = 1
    
    file_upper = (source_file or '').upper()
    sname_upper = (sheet_name or '').strip().upper()
    
    fallback_platform = 'General'
    if force_platform and force_platform != 'General':
        fallback_platform = force_platform
    elif 'AJIO' in file_upper or 'REPORT' in file_upper:
        fallback_platform = 'AJIO'
    elif 'MYNTRA' in file_upper or ('SUMMARY' in file_upper and 'FK' not in file_upper and 'FLIPKART' not in file_upper and 'REPORT' not in file_upper):
        fallback_platform = 'Myntra'
    elif 'FLIPKART' in file_upper or 'FK' in file_upper:
        fallback_platform = 'Flipkart'
    elif 'AJIO' in sname_upper or 'SHORT LIST' in sname_upper:
        fallback_platform = 'AJIO'
    elif 'MYNTRA' in sname_upper or 'PARTY' in sname_upper:
        fallback_platform = 'Myntra'
    elif 'FLIPKART' in sname_upper or ('SUMMARY' in sname_upper and 'INVOICE' not in sname_upper):
        fallback_platform = 'Flipkart'

    while i < len(raw_rows):
        r1 = raw_rows[i]
        if r1 and r1[0]:
            party_name = str(r1[0]).strip()
            status = str(r1[1]).strip() if len(r1) > 1 and r1[1] is not None else ''
            invoice_range = ''
            if i + 1 < len(raw_rows):
                r2 = raw_rows[i + 1]
                if r2 and r2[0] is not None:
                    invoice_range = str(r2[0]).strip()
            
            platform = fallback_platform
            inv_upper = invoice_range.upper()
            if inv_upper.startswith('AJ27S'):
                platform = 'AJIO'
            elif inv_upper.startswith('MY27S'):
                platform = 'Myntra'
            elif inv_upper.startswith('FK27S'):
                platform = 'Flipkart'
            
            items.append({
                'id': item_id,
                'party_name': party_name,
                'status': status,
                'invoice_range': invoice_range,
                'platform': platform,
                'sheet_name': sheet_name,
                'source_file': source_file
            })
            item_id += 1
            i += 2
        else:
            i += 1
    return items

def write_block_sheet(ws, items):
    """Writes 3-row-per-entry checklist data with vivid Green / Red block styling in Excel"""
    done_card_fill = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
    done_status_fill = PatternFill(start_color="34D399", end_color="34D399", fill_type="solid")
    done_status_font = Font(name="Calibri", size=10, bold=True, color="064E3B")
    done_party_font = Font(name="Calibri", size=10, bold=True, color="065F46")
    done_inv_font = Font(name="Calibri", size=10, color="047857")

    not_card_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    not_status_fill = PatternFill(start_color="F87171", end_color="F87171", fill_type="solid")
    not_status_font = Font(name="Calibri", size=10, bold=True, color="7F1D1D")
    not_party_font = Font(name="Calibri", size=10, bold=True, color="991B1B")
    not_inv_font = Font(name="Calibri", size=10, color="B91C1C")

    pending_party_font = Font(name="Calibri", size=10, bold=True, color="111827")
    pending_inv_font = Font(name="Calibri", size=10, color="4B5563")

    border_thin = Side(border_style="thin", color="D1D5DB")
    border_done = Side(border_style="thin", color="6EE7B7")
    border_not = Side(border_style="thin", color="FCA5A5")

    center_align = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    
    for item in items:
        party = item.get('party_name', '').strip()
        status = item.get('status', '').strip()
        inv_range = item.get('invoice_range', '').strip()
        
        if not party:
            continue
            
        r1_num = ws.max_row + (1 if ws.max_row > 1 or ws.cell(1, 1).value is not None else 0)
        c1 = ws.cell(row=r1_num, column=1, value=party)
        c2 = ws.cell(row=r1_num, column=2, value=status if status else None)
        
        r2_num = r1_num + 1
        c3 = ws.cell(row=r2_num, column=1, value=inv_range if inv_range else 'N/A')
        c4 = ws.cell(row=r2_num, column=2, value='')

        st_upper = status.upper() if status else ''
        
        if st_upper in ['DONE', 'ALL DONE SALE AND PURCHASE', 'ONLY SALE DONE']:
            c1.fill = done_card_fill
            c1.font = done_party_font
            c1.alignment = left_align
            c1.border = Border(left=border_done, top=border_done, right=border_done)

            c2.fill = done_status_fill
            c2.font = done_status_font
            c2.alignment = center_align
            c2.border = Border(left=border_done, top=border_done, right=border_done)

            c3.fill = done_card_fill
            c3.font = done_inv_font
            c3.alignment = left_align
            c3.border = Border(left=border_done, bottom=border_done, right=border_done)

            c4.fill = done_card_fill
            c4.border = Border(left=border_done, bottom=border_done, right=border_done)
            
        elif st_upper in ['NOT', 'FAILED'] or 'DISPUTE' in st_upper or '0 PRICE' in st_upper or st_upper.startswith('OTHER'):
            c1.fill = not_card_fill
            c1.font = not_party_font
            c1.alignment = left_align
            c1.border = Border(left=border_not, top=border_not, right=border_not)

            c2.fill = not_status_fill
            c2.font = not_status_font
            c2.alignment = center_align
            c2.border = Border(left=border_not, top=border_not, right=border_not)

            c3.fill = not_card_fill
            c3.font = not_inv_font
            c3.alignment = left_align
            c3.border = Border(left=border_not, bottom=border_not, right=border_not)

            c4.fill = not_card_fill
            c4.border = Border(left=border_not, bottom=border_not, right=border_not)
            
        else:
            c1.font = pending_party_font
            c1.alignment = left_align
            c1.border = Border(left=border_thin, top=border_thin, right=border_thin)

            c2.alignment = center_align
            c2.border = Border(left=border_thin, top=border_thin, right=border_thin)

            c3.font = pending_inv_font
            c3.alignment = left_align
            c3.border = Border(left=border_thin, bottom=border_thin, right=border_thin)

            c4.border = Border(left=border_thin, bottom=border_thin, right=border_thin)
                
        r3_num = r2_num + 1
        ws.cell(row=r3_num, column=1, value='')
        
    ws.column_dimensions['A'].width = 48
    ws.column_dimensions['B'].width = 16

def refresh_master_cache():
    current_mtimes = get_files_mtime_hash()
    all_files = list(current_mtimes.keys())
    
    if MASTER_CACHE['combined_data'] and MASTER_CACHE['files_mtime'] == current_mtimes:
        return
    
    combined_detailed = []
    combined_block_sheets = {
        'Short List': [],
        'Party Details': [],
        'Summary': []
    }
    files_data = {}
    
    for f in all_files:
        filepath = os.path.join(BASE_DIR, f)
        f_upper = f.upper()
        file_plat = 'General'
        if 'AJIO' in f_upper or 'REPORT' in f_upper:
            file_plat = 'AJIO'
        elif 'MYNTRA' in f_upper or ('SUMMARY' in f_upper and 'FK' not in f_upper and 'FLIPKART' not in f_upper and 'REPORT' not in f_upper):
            file_plat = 'Myntra'
        elif 'FLIPKART' in f_upper or 'FK' in f_upper:
            file_plat = 'Flipkart'

        try:
            wb = openpyxl.load_workbook(filepath, data_only=True)
            detailed_rows = []
            block_sheets = {}
            
            for sname in wb.sheetnames:
                ws = wb[sname]
                if sname == 'Detailed Summary' or (ws.max_column and ws.max_column >= 10):
                    headers = [str(c.value).strip() if c.value is not None else '' for c in ws[1]]
                    for row_idx, r in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
                        if not any(r):
                            continue
                        row_dict = {'source_file': f, 'id': row_idx}
                        for h, val in zip(headers, r):
                            if h:
                                row_dict[h] = val if val is not None else ''
                        for dh in DETAILED_HEADERS:
                            if dh not in row_dict:
                                row_dict[dh] = ''
                        for int_col in ['Total Orders', 'New', 'Cancelled', 'Shipped', 'Delivered', 'Ready to Ship', 'PO Created', 'Others']:
                            try:
                                row_dict[int_col] = int(row_dict.get(int_col) or 0)
                            except:
                                row_dict[int_col] = 0
                        detailed_rows.append(row_dict)
                else:
                    items = parse_block_sheet(ws, sname, f, force_platform=file_plat)
                    block_sheets[sname] = items
                    s_upper = sname.strip().upper()
                    if s_upper in ['INVOICE SUMMARY', 'INVOICESUMMARY']:
                        if file_plat == 'AJIO' and 'Short List' not in block_sheets:
                            block_sheets['Short List'] = items
                        elif file_plat == 'Myntra' and 'Party Details' not in block_sheets:
                            block_sheets['Party Details'] = items
                        elif file_plat == 'Flipkart' and 'Summary' not in block_sheets:
                            block_sheets['Summary'] = items
                    
            files_data[f] = {
                'filename': f,
                'platform': file_plat,
                'is_combined': False,
                'available_files': all_files,
                'active_file': f,
                'sheetnames': wb.sheetnames,
                'detailed_rows': detailed_rows,
                'block_sheets': block_sheets
            }
            
            if detailed_rows:
                combined_detailed.extend(detailed_rows)
            for sname, items in block_sheets.items():
                s_upper = sname.strip().upper()
                if s_upper in ['INVOICE SUMMARY', 'INVOICESUMMARY']:
                    plat = file_plat
                    if plat == 'General' and items:
                        first_inv = (items[0].get('invoice_range') or '').upper()
                        if first_inv.startswith('AJ27S'): plat = 'AJIO'
                        elif first_inv.startswith('MY27S'): plat = 'Myntra'
                        elif first_inv.startswith('FK27S'): plat = 'Flipkart'
                    
                    if plat == 'AJIO':
                        combined_block_sheets['Short List'].extend(items)
                    elif plat == 'Myntra':
                        combined_block_sheets['Party Details'].extend(items)
                    elif plat == 'Flipkart':
                        combined_block_sheets['Summary'].extend(items)
                    else:
                        combined_block_sheets.setdefault(sname, []).extend(items)
                elif sname in ['Short List', 'Party Details', 'Summary']:
                    combined_block_sheets[sname].extend(items)
                else:
                    if sname not in combined_block_sheets:
                        combined_block_sheets[sname] = []
                    combined_block_sheets[sname].extend(items)
        except Exception as e:
            print(f"Error parsing {f}: {e}")
            
    for sname, items in combined_block_sheets.items():
        for idx, item in enumerate(items, 1):
            item['id'] = idx
            
    for idx, r in enumerate(combined_detailed, 1):
        r['id'] = idx

    total_vendors = len(combined_detailed)
    total_orders = sum(r.get('Total Orders', 0) for r in combined_detailed)
    total_shipped = sum(r.get('Shipped', 0) for r in combined_detailed)
    total_delivered = sum(r.get('Delivered', 0) for r in combined_detailed)
    total_cancelled = sum(r.get('Cancelled', 0) for r in combined_detailed)
    total_new = sum(r.get('New', 0) for r in combined_detailed)
    total_ready_to_ship = sum(r.get('Ready to Ship', 0) for r in combined_detailed)
    total_po_created = sum(r.get('PO Created', 0) for r in combined_detailed)
    total_others = sum(r.get('Others', 0) for r in combined_detailed)

    MASTER_CACHE['files_mtime'] = current_mtimes
    MASTER_CACHE['files_data'] = files_data
    MASTER_CACHE['combined_data'] = {
        'filename': 'Combined (All 3 Files)',
        'is_combined': True,
        'available_files': all_files,
        'active_file': '__all__',
        'sheetnames': list(combined_block_sheets.keys()),
        'detailed_rows': combined_detailed,
        'block_sheets': combined_block_sheets,
        'stats': {
            'total_vendors': total_vendors,
            'total_orders': total_orders,
            'total_shipped': total_shipped,
            'total_delivered': total_delivered,
            'total_cancelled': total_cancelled,
            'total_new': total_new,
            'total_ready_to_ship': total_ready_to_ship,
            'total_po_created': total_po_created,
            'total_others': total_others
        }
    }

refresh_master_cache()

@app.after_request
def add_header(response):
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/data', methods=['GET'])
def get_data():
    refresh_master_cache()
    filename = request.args.get('filename', '__all__')
    
    if filename == '__all__' or not filename:
        return jsonify({'success': True, 'data': MASTER_CACHE['combined_data']})
    
    if filename in MASTER_CACHE['files_data']:
        single = MASTER_CACHE['files_data'][filename]
        det = single['detailed_rows']
        single_data = {
            'filename': filename,
            'is_combined': False,
            'available_files': get_workspace_files(),
            'active_file': filename,
            'sheetnames': single['sheetnames'],
            'detailed_rows': det,
            'block_sheets': single['block_sheets'],
            'stats': {
                'total_vendors': len(det),
                'total_orders': sum(r.get('Total Orders', 0) for r in det),
                'total_shipped': sum(r.get('Shipped', 0) for r in det),
                'total_delivered': sum(r.get('Delivered', 0) for r in det),
                'total_cancelled': sum(r.get('Cancelled', 0) for r in det),
                'total_new': sum(r.get('New', 0) for r in det),
                'total_ready_to_ship': sum(r.get('Ready to Ship', 0) for r in det),
                'total_po_created': sum(r.get('PO Created', 0) for r in det),
                'total_others': sum(r.get('Others', 0) for r in det)
            }
        }
        return jsonify({'success': True, 'data': single_data})
        
    return jsonify({'success': False, 'error': f'File not found: {filename}'}), 400

@app.route('/api/save', methods=['POST'])
def save_data():
    payload = request.get_json()
    if not payload:
        return jsonify({'success': False, 'error': 'No data provided'}), 400
    
    filename = payload.get('filename', '__all__')
    detailed_rows = payload.get('detailed_rows', [])
    block_sheets = payload.get('block_sheets', {})
    
    saved_files = []
    backups = []
    
    if filename == '__all__':
        all_files = get_workspace_files()
        
        # 1. Save Detailed Summary + Invoice Summary to Summary_Report / AJIO file
        report_file = next((f for f in all_files if 'AJIO' in f.upper() or 'REPORT' in f.upper()), 'AJIO_Invoice_Summary.xlsx')
        b1 = create_backup(report_file)
        if b1: backups.append(b1)
        
        wb_rep = openpyxl.Workbook()
        if detailed_rows:
            ws1 = wb_rep.active
            ws1.title = 'Detailed Summary'
            ws1.append(DETAILED_HEADERS)
            for r_idx, row_data in enumerate(detailed_rows, start=2):
                row_vals = [row_data.get(h, '') for h in DETAILED_HEADERS]
                ws1.append(row_vals)
            ws_sl = wb_rep.create_sheet('Invoice Summary')
        else:
            ws_sl = wb_rep.active
            ws_sl.title = 'Invoice Summary'
            
        ajio_items = block_sheets.get('Short List') or block_sheets.get('Invoice Summary') or []
        if ajio_items:
            write_block_sheet(ws_sl, ajio_items)
            
        wb_rep.save(os.path.join(BASE_DIR, report_file))
        saved_files.append(report_file)
        
        # 2. Save Invoice Summary to Myntra file
        summary_file = next((f for f in all_files if 'MYNTRA' in f.upper() or ('SUMMARY' in f.upper() and 'REPORT' not in f.upper() and 'FK' not in f.upper() and 'FLIPKART' not in f.upper())), 'MYNTRA_Invoice_Summary.xlsx')
        b2 = create_backup(summary_file)
        if b2: backups.append(b2)
        
        wb_sum = openpyxl.Workbook()
        ws_pd = wb_sum.active
        ws_pd.title = 'Invoice Summary'
        myntra_items = block_sheets.get('Party Details') or []
        if myntra_items:
            write_block_sheet(ws_pd, myntra_items)
        wb_sum.save(os.path.join(BASE_DIR, summary_file))
        saved_files.append(summary_file)
        
        # 3. Save Invoice Summary to Flipkart file
        fk_file = next((f for f in all_files if 'FLIPKART' in f.upper() or 'FK' in f.upper()), 'FLIPKART_Invoice_Summary.xlsx')
        b3 = create_backup(fk_file)
        if b3: backups.append(b3)
        
        wb_fk = openpyxl.Workbook()
        ws_fk = wb_fk.active
        ws_fk.title = 'Invoice Summary'
        fk_items = block_sheets.get('Summary') or []
        if fk_items:
            write_block_sheet(ws_fk, fk_items)
        wb_fk.save(os.path.join(BASE_DIR, fk_file))
        saved_files.append(fk_file)
        
        MASTER_CACHE['combined_data'] = None
        refresh_master_cache()
        
        return jsonify({
            'success': True,
            'message': f'All 3 Excel files saved with colors! ({", ".join(saved_files)})',
            'saved_files': saved_files,
            'backups': backups
        })
    else:
        filepath = os.path.join(BASE_DIR, filename)
        b = create_backup(filename)
        wb = openpyxl.Workbook()
        
        if detailed_rows:
            ws1 = wb.active
            ws1.title = 'Detailed Summary'
            ws1.append(DETAILED_HEADERS)
            for r_idx, row_data in enumerate(detailed_rows, start=2):
                row_vals = [row_data.get(h, '') for h in DETAILED_HEADERS]
                ws1.append(row_vals)
        else:
            wb.remove(wb.active)
            
        for sname, items in block_sheets.items():
            if items:
                ws = wb.create_sheet(title=sname)
                write_block_sheet(ws, items)
                
        if len(wb.sheetnames) == 0:
            wb.create_sheet('Summary')
            
        wb.save(filepath)
        
        MASTER_CACHE['combined_data'] = None
        refresh_master_cache()
        return jsonify({
            'success': True,
            'message': f'Saved {filename} with colors successfully!',
            'backup': b,
            'filename': filename
        })

@app.route('/api/clear', methods=['POST'])
def clear_data():
    """Completely clears uploaded excel data / files after taking safe backup"""
    payload = request.get_json() or {}
    clear_files = payload.get('clear_files', True)
    
    all_files = get_workspace_files()
    backups = []
    
    # 1. Take safety backups of existing files
    for f in all_files:
        b = create_backup(f)
        if b:
            backups.append(b)
            
    # 2. Reset / remove uploaded workspace files if requested
    if clear_files:
        for f in all_files:
            filepath = os.path.join(BASE_DIR, f)
            try:
                os.remove(filepath)
            except Exception as e:
                print(f"Error removing {f}: {e}")
                
    # 3. Invalidate cache completely
    global MASTER_CACHE
    MASTER_CACHE = {
        'files_mtime': {},
        'combined_data': None,
        'files_data': {}
    }
    refresh_master_cache()
    
    return jsonify({
        'success': True,
        'message': 'All uploaded Excel data cleared! (Safely saved in backups)',
        'backups': backups
    })

@app.route('/api/upload', methods=['POST'])
def upload_files():
    platform = (request.form.get('platform') or '').strip().upper()
    uploaded_files = request.files.getlist('files')
    if not uploaded_files:
        if 'file' in request.files:
            uploaded_files = [request.files['file']]
            
    if not uploaded_files or uploaded_files[0].filename == '':
        return jsonify({'success': False, 'error': 'No file selected'}), 400
    
    saved_names = []
    for file in uploaded_files:
        if file.filename.endswith('.xlsx'):
            raw_name = file.filename
            if platform == 'AJIO':
                if not ('AJIO' in raw_name.upper() or 'REPORT' in raw_name.upper()):
                    save_name = f"AJIO_{raw_name}"
                else:
                    save_name = raw_name
            elif platform == 'MYNTRA':
                if not ('MYNTRA' in raw_name.upper()):
                    save_name = f"MYNTRA_{raw_name}"
                else:
                    save_name = raw_name
            elif platform == 'FLIPKART':
                if not ('FLIPKART' in raw_name.upper() or 'FK' in raw_name.upper()):
                    save_name = f"FLIPKART_{raw_name}"
                else:
                    save_name = raw_name
            else:
                save_name = raw_name

            dst_path = os.path.join(BASE_DIR, save_name)
            if os.path.exists(dst_path):
                create_backup(save_name)
            file.save(dst_path)
            saved_names.append(save_name)
            
    MASTER_CACHE['combined_data'] = None
    refresh_master_cache()
    
    return jsonify({
        'success': True,
        'saved_files': saved_names,
        'saved_file': saved_names[0] if saved_names else '',
        'platform': platform,
        'message': f'Uploaded {len(saved_names)} file(s) successfully!'
    })

@app.route('/api/shortlist/sync', methods=['POST'])
def sync_shortlist():
    payload = request.get_json() or {}
    detailed_rows = payload.get('detailed_rows', [])
    existing_items = payload.get('existing_items', [])
    target_sheet = payload.get('sheet_name', 'Short List')
    
    status_map = {item.get('party_name', '').strip(): item.get('status', '') for item in existing_items}
    
    new_items = []
    for r in detailed_rows:
        party = r.get('Party Name', '').strip()
        inv = r.get('Invoice Range', '').strip() or 'N/A'
        if party:
            new_items.append({
                'id': len(new_items) + 1,
                'party_name': party,
                'status': status_map.get(party, ''),
                'invoice_range': inv,
                'sheet_name': target_sheet
            })
            
    return jsonify({'success': True, 'items': new_items, 'sheet_name': target_sheet})

@app.route('/api/files', methods=['GET'])
def list_files():
    files = get_workspace_files()
    backups = [os.path.basename(f) for f in glob.glob(os.path.join(BACKUP_DIR, '*.xlsx'))]
    return jsonify({
        'success': True,
        'files': files,
        'backups': sorted(backups, reverse=True)
    })

@app.route('/api/export', methods=['GET'])
def export_file():
    filename = request.args.get('filename', '__all__')
    all_files = get_workspace_files()
    if filename == '__all__' or not filename:
        filename = all_files[0] if all_files else '18-08-2026-Summary_Report.xlsx'
        
    filepath = os.path.join(BASE_DIR, filename)
    if os.path.exists(filepath):
        return send_file(filepath, as_attachment=True, download_name=filename)
    return jsonify({'error': 'File not found'}), 404

# ==========================================
# 📦 ZIP BUNDLE API ENDPOINTS (AJIO, MYNTRA, FLIPKART)
# ==========================================

@app.route('/api/zip/upload', methods=['POST'])
def upload_zip_bundle():
    platform = request.form.get('platform', 'AJIO')
    zip_type = request.form.get('zip_type', 'order')
    
    file = request.files.get('file') or request.files.get('zip_file')
    if not file or file.filename == '':
        return jsonify({'success': False, 'error': 'No ZIP file selected for upload'}), 400
        
    if not file.filename.lower().endswith('.zip'):
        return jsonify({'success': False, 'error': 'Selected file must be a .zip file'}), 400
        
    try:
        res = zip_processor.handle_zip_upload(platform, zip_type, file)
        return jsonify(res)
    except Exception as e:
        return jsonify({'success': False, 'error': f'ZIP upload failed: {str(e)}'}), 500

@app.route('/api/zip/status', methods=['GET'])
def get_zip_status():
    try:
        status = zip_processor.get_all_zip_status()
        return jsonify({'success': True, 'data': status})
    except Exception as e:
        return jsonify({'success': False, 'error': f'Failed to load ZIP status: {str(e)}'}), 500

@app.route('/api/zip/party_files', methods=['GET'])
def get_party_zip_files():
    platform = request.args.get('platform', 'AJIO')
    party_code = request.args.get('party_code', '').strip()
    if not party_code:
        return jsonify({'success': False, 'error': 'party_code is required'}), 400
        
    bundle = zip_processor.get_party_bundle(platform, party_code)
    return jsonify({'success': True, 'data': bundle})

@app.route('/api/zip/download/<platform>/<party_code>/<category>/<path:filename>', methods=['GET'])
def download_zip_party_file(platform, party_code, category, filename):
    p = zip_processor.normalize_platform(platform)
    safe_file = os.path.basename(filename)
    target_path = zip_processor.ensure_file_on_disk(p, party_code, category, safe_file)
    if target_path and os.path.exists(target_path):
        return send_file(target_path, as_attachment=True, download_name=safe_file)
    return jsonify({'error': 'File not found in zip storage or Google Drive'}), 404

@app.route('/api/zip/download_party_bundle/<platform>/<party_code>', methods=['GET'])
def download_party_bundle_zip(platform, party_code):
    p = zip_processor.normalize_platform(platform)
    party_code = str(party_code).strip()
    
    bundle = zip_processor.get_party_bundle(p, party_code)
    if not (bundle['has_order_file'] or bundle['has_od'] or bundle['has_pr'] or bundle['has_two_more_invoice'] or bundle['has_details'] or bundle['has_summary']):
        return jsonify({'error': f'No files found for party {party_code} on {p}'}), 404
        
    temp_zip = os.path.join(zip_processor.ZIP_STORAGE_DIR, f"{party_code}_{p}_bundle.zip")
    zip_processor.export_party_as_zip(p, party_code, temp_zip)
    
    if os.path.exists(temp_zip):
        @after_this_request
        def remove_bundle_file(response):
            try:
                if os.path.exists(temp_zip):
                    os.remove(temp_zip)
            except Exception:
                pass
            return response
        return send_file(temp_zip, as_attachment=True, download_name=f"{party_code}_{p}_files_bundle.zip")
    return jsonify({'error': 'Failed to generate party bundle zip'}), 500

@app.route('/api/zip/cleanup_expired', methods=['GET', 'POST'])
def cleanup_expired_zip_route():
    result = zip_processor.clean_expired_zip_data(force=True)
    return jsonify(result)

@app.route('/api/zip/clear', methods=['POST'])
def clear_zip_storage_route():
    payload = request.get_json() or {}
    platform = payload.get('platform')
    res = zip_processor.clear_zip_storage_data(platform)
    plat_str = platform if platform and str(platform).strip().upper() != 'ALL' else 'ALL platforms'
    drive_info = ""
    if isinstance(res, dict) and res.get('drive_response') and isinstance(res['drive_response'], dict):
        drive_info = f" ({res['drive_response'].get('message', 'Google Drive synced')})"
    return jsonify({
        'success': True, 
        'message': f"Cleared ZIP storage for {plat_str} locally and on Backblaze B2{drive_info}.",
        'details': res
    })

@app.route('/api/zip/delete_party', methods=['POST'])
def delete_party_zip_route():
    payload = request.get_json() or {}
    platform = payload.get('platform', 'AJIO')
    party_code = payload.get('party_code')
    if not party_code:
        return jsonify({'success': False, 'error': 'party_code is required'}), 400
    res = zip_processor.delete_party_zip_data(platform, party_code)
    return jsonify({
        'success': True,
        'message': f"Party {party_code} ({platform}) deleted locally and on Backblaze B2.",
        'details': res
    })

@app.route('/api/zip/sync_drive', methods=['GET', 'POST'])
def sync_zip_drive():
    res = zip_processor.sync_all_from_drive()
    return jsonify(res)

@app.route('/api/zip/b2_usage', methods=['GET'])
def get_b2_usage_route():
    try:
        stats = zip_processor.get_b2_usage_stats()
        return jsonify(stats)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# ==========================================
# 📊 TAX REPORT API ENDPOINTS (AJIO, MYNTRA, FLIPKART)
# ==========================================

@app.route('/api/tax/upload', methods=['POST'])
def upload_tax_report():
    report_type = request.form.get('report_type', 'SALE')
    platform = request.form.get('platform', 'AJIO')
    month = request.form.get('month', '')
    
    files = request.files.getlist('files[]') or request.files.getlist('files')
    if not files and 'file' in request.files:
        files = [request.files['file']]
        
    if not files or files[0].filename == '':
        return jsonify({'success': False, 'error': 'No file selected for upload'}), 400

    res = tax_processor.process_tax_upload(platform, month, files, report_type=report_type)
    return jsonify(res)

@app.route('/api/tax/data', methods=['GET'])
def get_tax_data():
    force = request.args.get('force') in ('1', 'true', 'yes')
    data = tax_processor.get_all_tax_data(sync_drive=True, force_drive_sync=force)
    return jsonify({'success': True, 'data': data})

def _serve_tax_file(report_type, platform, month, filename):
    rt = tax_processor.normalize_report_type(report_type)
    p = tax_processor.normalize_platform(platform)
    m = tax_processor.normalize_month(month)
    safe_file = os.path.basename(filename)
    is_old = (
        '/old/' in request.path
        or filename.startswith('old/')
        or request.args.get('is_old', '').lower() in ('1', 'true', 'yes')
    )
    month_dir = tax_processor.get_tax_month_dir(p, m, report_type=rt)

    if is_old:
        target_path = os.path.join(month_dir, 'old', safe_file)
        sync_key = tax_processor.get_file_sync_key(p, m, safe_file, is_old=True, report_type=rt)
    else:
        target_path = os.path.join(month_dir, safe_file)
        sync_key = tax_processor.get_file_sync_key(p, m, safe_file, is_old=False, report_type=rt)

    if os.path.exists(target_path):
        if not tax_processor.is_invalid_drive_html_file(target_path):
            return send_file(target_path, as_attachment=True, download_name=safe_file)
        try:
            os.remove(target_path)
        except Exception:
            pass

    # Fallback to Google Drive via authorized GAS / Drive API (never redirect to unauthenticated HTML sign-in)
    manifest = tax_processor.load_sync_manifest()
    info = manifest.get(sync_key)
    if not info:
        for k, v in manifest.items():
            if k.lower() == sync_key.lower():
                info = v
                break
    if info and info.get('drive_file_id'):
        content = tax_processor.fetch_tax_file_from_drive(info['drive_file_id'], timeout=45)
        if content:
            tax_processor.cache_tax_file_bytes(target_path, content)
            mimetype = 'text/csv' if safe_file.lower().endswith('.csv') else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            return send_file(io.BytesIO(content), mimetype=mimetype, as_attachment=True, download_name=safe_file)
        return jsonify({'error': 'Failed to download file from Google Drive'}), 502

    return jsonify({'error': 'File not found'}), 404

@app.route('/api/tax/download/<report_type>/<platform>/<month>/<path:filename>', methods=['GET'])
def download_tax_file(report_type, platform, month, filename):
    return _serve_tax_file(report_type, platform, month, filename)

@app.route('/api/tax/download/<platform>/<month>/<path:filename>', methods=['GET'])
def download_tax_file_legacy(platform, month, filename):
    return _serve_tax_file('SALE', platform, month, filename)

def _serve_tax_month_zip(report_type, platform, month):
    rt = tax_processor.normalize_report_type(report_type)
    p = tax_processor.normalize_platform(platform)
    m = tax_processor.normalize_month(month)

    temp_zip = os.path.join(tax_processor.TAX_STORAGE_DIR, f"{rt}_{p}_{m}_tax_reports.zip")
    try:
        success = tax_processor.export_month_as_zip(p, m, temp_zip, report_type=rt)
    except Exception as e:
        return jsonify({'error': f'Failed to generate tax ZIP: {str(e)}'}), 500

    if not success or not os.path.exists(temp_zip):
        return jsonify({'error': f'No files found for {rt} / {p} in {m}'}), 404

    @after_this_request
    def remove_zip(response):
        try:
            if os.path.exists(temp_zip):
                os.remove(temp_zip)
        except Exception:
            pass
        return response

    return send_file(temp_zip, as_attachment=True, download_name=f"{rt}_{p}_{m.upper()}_TaxReports.zip")

@app.route('/api/tax/download_zip/<report_type>/<platform>/<month>', methods=['GET'])
def download_tax_month_zip(report_type, platform, month):
    return _serve_tax_month_zip(report_type, platform, month)

@app.route('/api/tax/download_zip/<platform>/<month>', methods=['GET'])
def download_tax_month_zip_legacy(platform, month):
    return _serve_tax_month_zip('SALE', platform, month)

@app.route('/api/tax/start_download_zip', methods=['POST'])
def start_tax_download_zip():
    payload = request.get_json() or {}
    report_type = payload.get('report_type', 'SALE')
    platform = payload.get('platform', 'AJIO')
    month = payload.get('month', '')
    res = tax_processor.start_bg_tax_zip(platform, month, report_type=report_type)
    status_code = 200 if res.get('success') else 404
    return jsonify(res), status_code

@app.route('/api/tax/download_zip_status/<job_id>', methods=['GET'])
def get_tax_download_zip_status(job_id):
    res = tax_processor.get_bg_tax_zip_status(job_id)
    status_code = 200 if res.get('success') else 404
    return jsonify(res), status_code

@app.route('/api/tax/fetch_ready_zip/<job_id>', methods=['GET'])
def fetch_ready_tax_zip(job_id):
    zip_path, zip_filename, err = tax_processor.consume_bg_tax_zip(job_id)
    if err or not zip_path:
        return jsonify({'success': False, 'error': err or 'ZIP unavailable'}), 410

    @after_this_request
    def cleanup_consumed_zip(response):
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
        except Exception:
            pass
        return response

    return send_file(zip_path, as_attachment=True, download_name=zip_filename)

@app.route('/api/tax/rename', methods=['POST'])
def rename_tax_file_route():
    payload = request.get_json() or {}
    report_type = payload.get('report_type', 'SALE')
    platform = payload.get('platform', 'AJIO')
    month = payload.get('month', '')
    old_name = payload.get('old_filename', '').strip()
    new_name = payload.get('new_filename', '').strip()

    if not old_name or not new_name:
        return jsonify({'success': False, 'error': 'Filename cannot be empty'}), 400

    res = tax_processor.rename_tax_file(platform, month, old_name, new_name, report_type=report_type)
    return jsonify(res)

@app.route('/api/tax/delete', methods=['POST'])
def delete_tax_file_route():
    payload = request.get_json() or {}
    report_type = payload.get('report_type', 'SALE')
    platform = payload.get('platform', 'AJIO')
    month = payload.get('month', '')
    filename = payload.get('filename', '').strip()
    is_old = bool(payload.get('is_old', False))

    if not filename:
        return jsonify({'success': False, 'error': 'Filename required'}), 400

    res = tax_processor.delete_tax_file(platform, month, filename, is_old=is_old, report_type=report_type)
    return jsonify(res)

@app.route('/api/tax/delete_bulk', methods=['POST'])
def delete_tax_files_bulk_route():
    payload = request.get_json() or {}
    items = payload.get('items', [])
    if not items or not isinstance(items, list):
        return jsonify({'success': False, 'error': 'No items provided for bulk deletion'}), 400
    res = tax_processor.delete_tax_files_bulk(items)
    return jsonify(res)

@app.route('/api/tax/delete_all', methods=['POST'])
def delete_all_tax_files_route():
    payload = request.get_json() or {}
    report_type = payload.get('report_type', 'SALE')
    platform = payload.get('platform', 'AJIO')
    month = payload.get('month', '')
    include_old = bool(payload.get('include_old', True))

    if not month:
        return jsonify({'success': False, 'error': 'Month required'}), 400

    res = tax_processor.delete_all_tax_files(platform, month, include_old=include_old, report_type=report_type)
    return jsonify(res)

@app.route('/api/tax/config', methods=['GET', 'POST'])
def tax_config_route():
    if request.method == 'POST':
        payload = request.get_json() or {}
        cfg = tax_processor.load_tax_config()
        if 'folder_id' in payload:
            cfg['folder_id'] = payload['folder_id'].strip()
        if 'gas_url' in payload:
            cfg['gas_url'] = payload['gas_url'].strip()
        tax_processor.save_tax_config(cfg)
        status = tax_processor.reload_gdrive_connection()
        if cfg.get('gas_url'):
            status['gas_configured'] = True
            status['gas_url'] = cfg.get('gas_url')
            status['connected'] = True
            status['message'] = 'Google Apps Script Drive Sync Active'
        return jsonify({'success': True, 'config': cfg, 'status': status})
    else:
        cfg = tax_processor.load_tax_config()
        status = tax_processor.gdrive.get_status()
        if cfg.get('gas_url'):
            status['gas_configured'] = True
            status['gas_url'] = cfg.get('gas_url')
            status['connected'] = True
            status['message'] = 'Google Apps Script Drive Sync Active'
        return jsonify({'success': True, 'config': cfg, 'status': status})

@app.route('/api/tax/sync_file', methods=['POST'])
def sync_single_tax_file_route():
    payload = request.get_json() or {}
    report_type = payload.get('report_type', 'SALE')
    platform = payload.get('platform', 'AJIO')
    month = payload.get('month', '')
    filename = payload.get('filename', '').strip()
    is_old = bool(payload.get('is_old', False))

    if not filename or not month:
        return jsonify({'success': False, 'error': 'Month and Filename required'}), 400

    res = tax_processor.sync_single_tax_file(platform, month, filename, is_old=is_old, report_type=report_type)
    return jsonify(res)

@app.route('/api/tax/sync_to_drive', methods=['POST'])
def sync_tax_to_drive():
    payload = request.get_json() or {}
    report_type = payload.get('report_type')
    platform = payload.get('platform')
    month = payload.get('month')
    res = tax_processor.sync_all_local_to_drive(platform, month, report_type=report_type)
    return jsonify(res)

@app.route('/api/tax/sync_drive_structure', methods=['POST'])
def sync_drive_structure():
    res = tax_processor.sync_with_google_drive()
    return jsonify(res)

@app.route('/api/tax/start_sync', methods=['POST'])
def start_tax_sync():
    payload = request.get_json() or {}
    report_type = payload.get('report_type', 'SALE')
    platform = payload.get('platform', 'AJIO')
    month = payload.get('month', '')
    res = tax_processor.start_bg_sync(platform, month, report_type=report_type)
    return jsonify(res)

@app.route('/api/tax/sync_status', methods=['GET'])
def get_tax_sync_status():
    res = tax_processor.get_bg_sync_status()
    return jsonify(res)

@app.route('/api/tax/cancel_sync', methods=['POST'])
def cancel_tax_sync():
    res = tax_processor.cancel_bg_sync()
    return jsonify(res)

# Startup check & periodic background cleanup of expired files (respects full 9-hour expiry)
def _zip_expiry_cleanup_worker():
    try:
        zip_processor.clean_expired_zip_data(force=False, skip_drive_restore=False)
    except Exception as _startup_clean_err:
        print(f"Startup zip cleanup note: {_startup_clean_err}")
    while True:
        time.sleep(900)  # Check every 15 minutes
        try:
            zip_processor.clean_expired_zip_data(force=False, skip_drive_restore=False)
        except Exception as _periodic_clean_err:
            print(f"Periodic zip cleanup note: {_periodic_clean_err}")

threading.Thread(target=_zip_expiry_cleanup_worker, daemon=True).start()

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print("=" * 60)
    print(f">> Instant High-Speed Server is running on port {port}...")
    print(f">> Open http://localhost:{port} in your browser")
    print("=" * 60)
    app.run(host='0.0.0.0', port=port, debug=False)

