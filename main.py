import os
import time
import shutil
import threading
import difflib
import fnmatch
from datetime import datetime
from flask import Flask, request, redirect, url_for, Response

# ======== CONFIGURE THESE ========
LOCAL_ROOT = r"C:\Users\tbates\Python"    # Parent folder containing all local projects
NETWORK_ROOT = r"\\aerofile\Files\USA\Engineering\10. Released Software"         # Base network path - user selects subfolder
BACKUP_DIR = r"C:\Users\tbates\Python\Project Monitor\backups"  # Where to store backup files
HOST = "127.0.0.1"
PORT = 5299
SCAN_INTERVAL_SECONDS = 30
MTIME_TOLERANCE_SECONDS = 2

# Smart ignore patterns (wildcard support with *)
IGNORE_PATTERNS = [
    # Python
    '*.pyc', '*.pyo', '*.pyd', '__pycache__/*', '*.egg-info/*',
    # Development
    '.git/*', '.gitignore', '.vs/*', '.vscode/*', '.idea/*',
    # Logs and temp
    '*.log', 'logs/*', 'temp/*', 'tmp/*', '*.tmp',
    # Build/dist
    'build/*', 'dist/*', 'node_modules/*', 'target/*',
    # OS
    'Thumbs.db', '.DS_Store', 'desktop.ini',
    # Custom (add your patterns here)
    '*.bak', '*.backup', 'backups/*'
]
# =================================

app = Flask(__name__)
state_lock = threading.Lock()
current_diffs = []
last_scan_time = None
current_local_folder = ""
current_network_department = ""
current_network_project = ""
# Mode settings
deployment_mode = False
flatten_copy_mode = False

def should_ignore_path(rel_path: str) -> bool:
    """Check if a file should be ignored based on IGNORE_PATTERNS"""
    # Normalize path separators
    normalized_path = rel_path.replace("\\", "/")
    
    for pattern in IGNORE_PATTERNS:
        # Handle directory patterns (ending with /*)
        if pattern.endswith('/*'):
            dir_pattern = pattern[:-2]
            if normalized_path.startswith(dir_pattern + '/') or normalized_path == dir_pattern:
                return True
        # Handle file patterns
        elif fnmatch.fnmatch(normalized_path, pattern):
            return True
        # Also check just the filename for patterns like *.pyc
        elif '/' not in pattern and fnmatch.fnmatch(os.path.basename(normalized_path), pattern):
            return True
    
    return False

def build_manifest(root_dir: str) -> dict[str, dict]:
    manifest: dict[str, dict] = {}
    # Basic folders to skip during os.walk (performance optimization)
    skip_dirs = {'.git', '__pycache__', 'node_modules', '.vs', '.vscode', '.idea'}
    
    for base, dirs, files in os.walk(root_dir):
        # Remove ignored directories from dirs list to prevent os.walk from entering them
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        
        for file_name in files:
            full_path = os.path.join(base, file_name)
            rel_path = os.path.relpath(full_path, root_dir)
            
            # Apply smart ignore patterns
            if should_ignore_path(rel_path):
                continue
                
            try:
                stat = os.stat(full_path)
                manifest[rel_path.replace("\\", "/")] = {
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                }
            except FileNotFoundError:
                continue
            except PermissionError:
                continue
    return manifest

def classify_file(local_meta, remote_meta):
    if local_meta is None and remote_meta is None:
        return "unknown"
    if local_meta is None:
        return "only_remote"
    if remote_meta is None:
        return "only_local"
    same_size = local_meta["size"] == remote_meta["size"]
    mtime_diff = abs(local_meta["mtime"] - remote_meta["mtime"])
    if same_size and mtime_diff <= MTIME_TOLERANCE_SECONDS:
        return "identical"
    return "local_newer" if local_meta["mtime"] > remote_meta["mtime"] else "remote_newer"

def get_subfolders(root_dir: str) -> list[str]:
    """Get list of subdirectories in the root directory"""
    if not os.path.isdir(root_dir):
        print(f"WARNING: Directory not accessible: {root_dir}")
        print(f"Current user: {os.getenv('USERNAME', 'UNKNOWN')}")
        print(f"Current working directory: {os.getcwd()}")
        return []
    try:
        items = []
        for item in os.listdir(root_dir):
            full_path = os.path.join(root_dir, item)
            if os.path.isdir(full_path):
                items.append(item)
        return sorted(items)
    except (PermissionError, FileNotFoundError) as e:
        print(f"ERROR accessing {root_dir}: {e}")
        print(f"Current user: {os.getenv('USERNAME', 'UNKNOWN')}")
        return []

def get_network_structure() -> dict[str, list[str]]:
    """Get network folder structure: department -> list of projects"""
    structure = {}
    departments = get_subfolders(NETWORK_ROOT)
    
    for dept in departments:
        dept_path = os.path.join(NETWORK_ROOT, dept)
        projects = get_subfolders(dept_path)
        if projects:  # Only include departments that have project folders
            structure[dept] = projects
    
    return structure

def find_file_matches(local_manifest: dict, remote_manifest: dict) -> dict:
    """Find files that should be compared despite being in different folder structures"""
    matches = {}  # remote_path -> local_path
    
    # Create filename -> paths mapping for both sides
    remote_by_filename = {}
    local_by_filename = {}
    
    for remote_path in remote_manifest.keys():
        filename = os.path.basename(remote_path)
        if filename not in remote_by_filename:
            remote_by_filename[filename] = []
        remote_by_filename[filename].append(remote_path)
    
    for local_path in local_manifest.keys():
        filename = os.path.basename(local_path)
        if filename not in local_by_filename:
            local_by_filename[filename] = []
        local_by_filename[filename].append(local_path)
    
    # Match files by filename
    for filename, remote_paths in remote_by_filename.items():
        if filename in local_by_filename:
            local_paths = local_by_filename[filename]
            
            # For now, use simple matching (first local matches first remote)
            # Could be enhanced with more sophisticated matching later
            for i, remote_path in enumerate(remote_paths):
                if i < len(local_paths):
                    matches[remote_path] = local_paths[i]
    
    return matches

def compute_diffs(local_folder: str, network_department: str, network_project: str):
    if not local_folder or not network_department or not network_project:
        return []
    
    local_path = os.path.join(LOCAL_ROOT, local_folder)
    network_path = os.path.join(NETWORK_ROOT, network_department, network_project)
    
    local = build_manifest(local_path)
    remote = build_manifest(network_path)
    
    # Apply deployment mode with intelligent file matching
    global deployment_mode
    if deployment_mode:
        # Find cross-folder matches
        file_matches = find_file_matches(local, remote)
        
        diffs = []
        matched_local_files = set(file_matches.values())
        
        # Compare matched files (remote path as primary key)
        for remote_rel, local_rel in file_matches.items():
            status = classify_file(local.get(local_rel), remote.get(remote_rel))
            diffs.append({
                "rel": remote_rel,  # Use remote path as display path
                "status": status,
                "local": local.get(local_rel),
                "remote": remote.get(remote_rel),
                "local_path": local_rel,  # Track original local path
                "cross_folder": local_rel != remote_rel,  # Flag cross-folder matches
            })
        
        # Add remote-only files
        for remote_rel in remote.keys():
            if remote_rel not in file_matches:
                diffs.append({
                    "rel": remote_rel,
                    "status": "only_remote",
                    "local": None,
                    "remote": remote.get(remote_rel),
                    "local_path": None,
                    "cross_folder": False,
                })
        
        return sorted(diffs, key=lambda x: x["rel"])
    else:
        # Standard mode - exact path matching
        all_keys = set(local.keys()) | set(remote.keys())
        diffs = []
        for rel in sorted(all_keys):
            status = classify_file(local.get(rel), remote.get(rel))
            diffs.append({
                "rel": rel,
                "status": status,
                "local": local.get(rel),
                "remote": remote.get(rel),
                "local_path": rel,
                "cross_folder": False,
            })
        return diffs

def human_size(num: int | None) -> str:
    if num is None:
        return "-"
    for unit in ["B","KB","MB","GB","TB"]:
        if num < 1024.0:
            return f"{num:.0f} {unit}"
        num /= 1024.0
    return f"{num:.0f} PB"

def human_time(epoch: float | None) -> str:
    if epoch is None:
        return "-"
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")

def ensure_parent_dir(dest_path: str):
    parent = os.path.dirname(dest_path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)

def backup_if_exists(path: str, project_folder: str = "", location: str = ""):
    if os.path.exists(path):
        # Ensure backup directory exists
        os.makedirs(BACKUP_DIR, exist_ok=True)
        
        # Get relative path and create organized backup structure
        filename = os.path.basename(path)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        
        # Create subdirectory structure: backups/ProjectName/location/YYYYMMDD/
        date_str = datetime.now().strftime("%Y%m%d")
        backup_subdir = os.path.join(BACKUP_DIR, project_folder or "unknown", location or "unknown", date_str)
        os.makedirs(backup_subdir, exist_ok=True)
        
        # Create backup filename with timestamp
        name, ext = os.path.splitext(filename)
        backup_filename = f"{name}_{ts}{ext}.bak"
        backup_path = os.path.join(backup_subdir, backup_filename)
        
        try:
            shutil.copy2(path, backup_path)
            return backup_path
        except Exception as e:
            print(f"Warning: Could not create backup of {path}: {e}")
            return None
    return None

def copy_local_to_network(rel: str, local_folder: str, network_department: str, network_project: str, local_rel: str = None) -> tuple[bool, str]:
    """Copy file from local to network. In deployment mode, local_rel specifies actual local path."""
    local_path = os.path.join(LOCAL_ROOT, local_folder)
    network_path = os.path.join(NETWORK_ROOT, network_department, network_project)
    
    # Use local_rel if provided (for cross-folder deployment mode)
    src_rel = local_rel if local_rel else rel
    src = os.path.join(local_path, src_rel)
    
    # Apply flatten copy mode if enabled
    global flatten_copy_mode
    if flatten_copy_mode:
        # Copy to network root, using just the filename
        filename = os.path.basename(rel)
        dst = os.path.join(network_path, filename)
        dst_display = filename
    else:
        # Preserve folder structure (use network path structure)
        dst = os.path.join(network_path, rel)
        dst_display = rel
    
    if not os.path.isfile(src):
        return False, f"Source not found: {src}"
    try:
        ensure_parent_dir(dst)
        if os.path.exists(dst):
            backup_folder = f"{network_department}/{network_project}"
            backup_path = backup_if_exists(dst, backup_folder, "network")
            if backup_path:
                print(f"Backed up {dst} to {backup_path}")
        shutil.copy2(src, dst)
        
        if local_rel and local_rel != rel:
            # Cross-folder copy
            if flatten_copy_mode:
                return True, f"Copied {src_rel} → {dst_display} (local → network, cross-folder + flattened)"
            else:
                return True, f"Copied {src_rel} → {rel} (local → network, cross-folder)"
        elif flatten_copy_mode:
            return True, f"Copied {rel} → {dst_display} (local → network, flattened)"
        else:
            return True, f"Copied {rel} (local → network)"
    except Exception as e:
        return False, f"Error copying {rel}: {e}"

def copy_network_to_local(rel: str, local_folder: str, network_department: str, network_project: str) -> tuple[bool, str]:
    local_path = os.path.join(LOCAL_ROOT, local_folder)
    network_path = os.path.join(NETWORK_ROOT, network_department, network_project)
    
    src = os.path.join(network_path, rel)
    
    # Apply flatten copy mode if enabled
    global flatten_copy_mode
    if flatten_copy_mode:
        # Copy to local root, using just the filename
        filename = os.path.basename(rel)
        dst = os.path.join(local_path, filename)
        dst_display = filename
    else:
        # Preserve folder structure
        dst = os.path.join(local_path, rel)
        dst_display = rel
    
    if not os.path.isfile(src):
        return False, f"Source not found: {src}"
    try:
        ensure_parent_dir(dst)
        if os.path.exists(dst):
            backup_path = backup_if_exists(dst, local_folder, "local")
            if backup_path:
                print(f"Backed up {dst} to {backup_path}")
        shutil.copy2(src, dst)
        
        if flatten_copy_mode:
            return True, f"Copied {rel} → {dst_display} (network → local, flattened)"
        else:
            return True, f"Copied {rel} (network → local)"
    except Exception as e:
        return False, f"Error copying {rel}: {e}"

def delete_selected_files(file_list: list[str], local_folder: str, network_department: str, network_project: str, location: str) -> list[tuple[bool, str]]:
    """Delete selected files from either local or network location"""
    results = []
    
    if location not in ("local", "network"):
        return [(False, "Invalid location specified")]
    
    if location == "local":
        full_base_path = os.path.join(LOCAL_ROOT, local_folder)
        backup_folder = local_folder
    else:
        full_base_path = os.path.join(NETWORK_ROOT, network_department, network_project)
        backup_folder = f"{network_department}/{network_project}"
    
    for rel_path in file_list:
        full_path = os.path.join(full_base_path, rel_path)
        
        try:
            if not os.path.exists(full_path):
                results.append((False, f"File not found: {rel_path}"))
                continue
            
            if not os.path.isfile(full_path):
                results.append((False, f"Not a file: {rel_path}"))
                continue
            
            # Create backup before deletion
            backup_path = backup_if_exists(full_path, backup_folder, location)
            
            # Delete the file
            os.remove(full_path)
            
            if backup_path:
                results.append((True, f"Deleted {rel_path} from {location} (backed up to {os.path.basename(backup_path)})"))
            else:
                results.append((True, f"Deleted {rel_path} from {location} (backup failed)"))
            
        except PermissionError:
            results.append((False, f"Permission denied: {rel_path}"))
        except Exception as e:
            results.append((False, f"Error deleting {rel_path}: {e}"))
    
    return results

def rescan(local_folder: str = "", network_department: str = "", network_project: str = ""):
    global current_diffs, last_scan_time, current_local_folder, current_network_department, current_network_project
    
    # Update current settings if provided
    if local_folder:
        current_local_folder = local_folder
    if network_department:
        current_network_department = network_department
    if network_project:
        current_network_project = network_project
        
    diffs = compute_diffs(current_local_folder, current_network_department, current_network_project)
    with state_lock:
        current_diffs = diffs
        last_scan_time = datetime.now()

def bg_scan_loop():
    while True:
        try:
            rescan()
        except Exception:
            pass
        time.sleep(SCAN_INTERVAL_SECONDS)

def is_text_file(filename: str) -> bool:
    """Check if a file is likely a text file based on extension"""
    text_extensions = {
        '.py', '.js', '.ts', '.html', '.css', '.txt', '.md', '.json', 
        '.xml', '.yaml', '.yml', '.sql', '.c', '.cpp', '.h', '.java',
        '.cs', '.php', '.rb', '.go', '.rs', '.sh', '.bat', '.ps1',
        '.cfg', '.ini', '.conf', '.log'
    }
    _, ext = os.path.splitext(filename.lower())
    return ext in text_extensions

def get_status_color(status):
    colors = {
        "identical": "#e8f5e8",        # Light green
        "local_newer": "#fff3cd",      # Light yellow  
        "remote_newer": "#ffeaa7",     # Light orange
        "only_local": "#cce5ff",       # Light blue
        "only_remote": "#f8d7da",      # Light red
    }
    return colors.get(status, "#ffffff")

def render_table_rows(diffs) -> str:
    # Filter out identical files to focus on differences
    non_identical = [d for d in diffs if d["status"] != "identical"]
    
    if not non_identical:
        return ""
    
    rows = []
    for item in non_identical:
        rel = item["rel"]
        status = item["status"]
        local = item["local"]
        remote = item["remote"]
        local_path = item.get("local_path", rel)
        cross_folder = item.get("cross_folder", False)
        
        # Allow selection for copy operations (local_newer, only_local) and all files for delete operations
        selectable = status in ("local_newer", "only_local", "remote_newer", "only_remote")
        
        # For deployment mode, encode both paths in the checkbox value
        if cross_folder and local_path:
            checkbox_value = f"{rel}|{local_path}"  # remote_path|local_path
        else:
            checkbox_value = rel
            
        checkbox = f'<input type="checkbox" name="path" value="{checkbox_value}">' if selectable else ""
        bg_color = get_status_color(status)
        
        # Status badges for better visual clarity
        status_badge = {
            "local_newer": "🔄 Local Newer",
            "remote_newer": "⚠️ Remote Newer", 
            "only_local": "➕ Only Local",
            "only_remote": "❌ Only Remote"
        }.get(status, status)
        
        # Add cross-folder indicator
        if cross_folder:
            status_badge += " 📁"
            
        # Build display path with cross-folder info
        display_path = rel
        if cross_folder and local_path:
            display_path = f"{rel} ← {local_path}"
        
        # Add diff link for text files that exist in both locations
        diff_link = ""
        if (status in ("local_newer", "remote_newer") and 
            is_text_file(rel) and local and remote):
            diff_link = f' <a href="/diff?file={rel}" style="color: #0082BE; text-decoration: none; font-weight: 600;">📋 View Diff</a>'
        
        rows.append(
            f'<tr style="background-color: {bg_color};">'
            f"<td>{checkbox}</td>"
            f"<td><strong>{status_badge}</strong></td>"
            f"<td>{display_path}{diff_link}</td>"
            f"<td>{human_size(local['size']) if local else '-'}</td>"
            f"<td>{human_time(local['mtime']) if local else '-'}</td>"
            f"<td>{human_size(remote['size']) if remote else '-'}</td>"
            f"<td>{human_time(remote['mtime']) if remote else '-'}</td>"
            "</tr>"
        )
    return "\n".join(rows)

@app.route("/", methods=["GET"])
def index():
    with state_lock:
        diffs_snapshot = list(current_diffs)
        scan_time = last_scan_time
        local_folder = current_local_folder
        network_department = current_network_department
        network_project = current_network_project
    
    # Get current mode settings
    global deployment_mode, flatten_copy_mode
    
    # Get available folders
    local_folders = get_subfolders(LOCAL_ROOT)
    network_structure = get_network_structure()
    network_departments = list(network_structure.keys())
    
    # Create dropdown options
    local_options = "".join(f'<option value="{folder}" {"selected" if folder == local_folder else ""}>{folder}</option>' for folder in local_folders)
    dept_options = "".join(f'<option value="{dept}" {"selected" if dept == network_department else ""}>{dept}</option>' for dept in network_departments)
    
    # Create project options for currently selected department
    project_options = ""
    if network_department and network_department in network_structure:
        projects = network_structure[network_department]
        project_options = "".join(f'<option value="{proj}" {"selected" if proj == network_project else ""}>{proj}</option>' for proj in projects)
    
    rows_html = render_table_rows(diffs_snapshot)
    scan_str = scan_time.strftime("%Y-%m-%d %H:%M:%S") if scan_time else "n/a"
    
    # Show current comparison info and mode indicators
    current_comparison = ""
    mode_indicators = ""
    if local_folder and network_department and network_project:
        local_path = os.path.join(LOCAL_ROOT, local_folder)
        network_path = os.path.join(NETWORK_ROOT, network_department, network_project)
        current_comparison = f"<strong>Comparing:</strong> {local_path} ↔ {network_path}"
        
        # Add mode indicators
        active_modes = []
        if deployment_mode:
            active_modes.append("📦 Deployment Mode")
        if flatten_copy_mode:
            active_modes.append("📁 Flatten Copy")
        if active_modes:
            mode_indicators = f"<br><strong>Active Modes:</strong> {' | '.join(active_modes)}"
    
    html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Project Folder Monitor</title>
  <style>
    body {{ font-family: 'Source Sans Pro', -apple-system, BlinkMacSystemFont, 'Segoe UI', Arial, sans-serif; margin: 20px; color: #4B545E; background-color: #F7F8F8; }}
    table {{ border-collapse: collapse; width: 100%; }}
    th, td {{ border: 1px solid #ddd; padding: 6px; font-size: 13px; }}
    th {{ background: #f2f2f2; }}
    tr:nth-child(even) {{ background: #fafafa; }}
    .actions {{ margin: 15px 0; }}
    .note {{ color: #666; font-size: 12px; }}
    .selection {{ background: #f9f9f9; padding: 15px; border-radius: 5px; margin: 15px 0; }}
    .comparison {{ background: #e8f4f8; padding: 10px; border-radius: 5px; margin: 10px 0; }}
    .summary {{ background: #f8f9fa; padding: 15px; border-radius: 5px; margin: 15px 0; border-left: 4px solid #007acc; }}
    .summary-stats {{ display: flex; flex-wrap: wrap; gap: 15px; margin-top: 10px; }}
    .stat-item {{ background: white; padding: 8px 12px; border-radius: 4px; border: 1px solid #ddd; font-size: 14px; }}
    .differences {{ margin: 20px 0; }}
    select {{ padding: 5px; margin: 0 10px; font-size: 14px; }}
    button {{ padding: 8px 15px; margin: 0 5px; }}
    .folder-select {{ margin: 10px 0; }}
  </style>
  <script>
    function loadProjects() {{
      const deptSelect = document.getElementById('networkDept');
      const projSelect = document.getElementById('networkProj');
      const department = deptSelect.value;
      
      // Clear project dropdown
      projSelect.innerHTML = '<option value="">-- Loading Projects... --</option>';
      
      if (!department) {{
        projSelect.innerHTML = '<option value="">-- Select Department First --</option>';
        return;
      }}
      
      // Fetch projects for selected department
      fetch(`/get_projects/${{encodeURIComponent(department)}}`)
        .then(response => response.json())
        .then(data => {{
          if (data.success) {{
            projSelect.innerHTML = '<option value="">-- Select Project --</option>';
            data.projects.forEach(project => {{
              const option = document.createElement('option');
              option.value = project;
              option.textContent = project;
              projSelect.appendChild(option);
            }});
          }} else {{
            projSelect.innerHTML = '<option value="">-- Error Loading Projects --</option>';
            console.error('Error loading projects:', data.error);
          }}
        }})
        .catch(error => {{
          projSelect.innerHTML = '<option value="">-- Error Loading Projects --</option>';
          console.error('Fetch error:', error);
        }});
    }}
  </script>
</head>
<body>
  <h1 style="color: #4B545E; font-size: 20px; font-weight: 600; margin-bottom: 20px;">Project Folder Monitor</h1>
  
  <div class="selection">
    <h3>Select Folders to Compare</h3>
    <form method="post" action="/compare" target="_self">
      <div class="folder-select">
        <label><strong>Local Project:</strong></label>
        <select name="local_folder" required>
          <option value="">-- Select Local Folder --</option>
          {local_options}
        </select>
      </div>
      <div class="folder-select">
        <label><strong>Network Department:</strong></label>
        <select name="network_department" id="networkDept" required onchange="loadProjects()">
          <option value="">-- Select Department --</option>
          {dept_options}
        </select>
      </div>
      <div class="folder-select">
        <label><strong>Network Project:</strong></label>
        <select name="network_project" id="networkProj" required>
          <option value="">-- Select Project --</option>
          {project_options}
        </select>
      </div>
      <div class="mode-options" style="margin: 15px 0; padding: 10px; background: #f8f9fa; border-radius: 5px;">
        <h4 style="margin-top: 0;">Options:</h4>
        <label style="display: block; margin: 5px 0;">
          <input type="checkbox" name="deployment_mode" {"checked" if deployment_mode else ""}> 
          📦 <strong>Deployment Mode</strong> - Only show files that exist on network side (reduces noise from local-only files)
        </label>
        <label style="display: block; margin: 5px 0;">
          <input type="checkbox" name="flatten_copy_mode" {"checked" if flatten_copy_mode else ""}> 
          📁 <strong>Flatten Copy</strong> - Copy files to root without recreating folder structure
        </label>
      </div>
      <button type="submit" style="background: #0082BE; color: white;">Compare Folders</button>
    </form>
  </div>

  {f'<div class="comparison">{current_comparison}{mode_indicators}<br>Last scan: {scan_str}</div>' if current_comparison else ''}

  {f'''<div class="mode-toggle" style="background: #e8f4f8; padding: 10px; border-radius: 5px; margin: 10px 0;">
    <h4>Quick Mode Toggle:</h4>
    <form method="post" action="/toggle_modes" target="_self" style="display: inline-block;">
      <label style="margin-right: 15px;">
        <input type="checkbox" name="deployment_mode" {"checked" if deployment_mode else ""} onchange="this.form.submit()"> 
        📦 Deployment Mode
      </label>
      <label style="margin-right: 15px;">
        <input type="checkbox" name="flatten_copy_mode" {"checked" if flatten_copy_mode else ""} onchange="this.form.submit()"> 
        📁 Flatten Copy
      </label>
    </form>
  </div>''' if current_comparison else ''}

  <div class="actions">
    <form method="post" action="/rescan" target="_self" style="display:inline;">
      <button type="submit" {"disabled" if not current_comparison else ""} style="background: {('#C2C8CF' if not current_comparison else '#0082BE')}; color: white;">Rescan Current</button>
    </form>
  </div>

  {f'''<div class="summary">
    <h3>Comparison Summary</h3>
    <div class="summary-stats">
      <span class="stat-item">📁 Total files: {len(diffs_snapshot)}</span>
      <span class="stat-item">✅ Identical: {len([d for d in diffs_snapshot if d['status'] == 'identical'])}</span>
      <span class="stat-item">🔄 Local newer: {len([d for d in diffs_snapshot if d['status'] == 'local_newer'])}</span>
      <span class="stat-item">⚠️ Remote newer: {len([d for d in diffs_snapshot if d['status'] == 'remote_newer'])}</span>
      <span class="stat-item">➕ Only local: {len([d for d in diffs_snapshot if d['status'] == 'only_local'])}</span>
      <span class="stat-item">❌ Only remote: {len([d for d in diffs_snapshot if d['status'] == 'only_remote'])}</span>
    </div>
  </div>''' if diffs_snapshot else ''}

  {f'''<form method="post" id="fileActionsForm" target="_self">
    <div class="differences">
      <h3>File Differences (showing non-identical files only)</h3>
      {f'<p style="color: #28a745; font-weight: bold;">✅ All files are identical!</p>' if rows_html == "" else f'''<table>
        <thead>
          <tr>
            <th>Select</th>
            <th>Status</th>
            <th>Path</th>
            <th>Local size</th>
            <th>Local mtime</th>
            <th>Network size</th>
            <th>Network mtime</th>
          </tr>
        </thead>
        <tbody>
          {rows_html}
        </tbody>
      </table>'''}
    </div>
    
    <div class="file-actions" style="margin: 20px 0; padding: 15px; background: #f8f9fa; border-radius: 5px;">
      <h4>Actions for Selected Files:</h4>
      <div style="margin-bottom: 10px;">
        <strong>Copy Operations:</strong><br>
        <button type="submit" formaction="/apply" {"disabled" if not diffs_snapshot else ""} style="background: {('#C2C8CF' if not diffs_snapshot else '#459A34')}; color: white; padding: 10px 15px; margin: 5px; border: none; border-radius: 3px; cursor: pointer; transition: background-color 0.15s ease;" onmouseover="if(!this.disabled) this.style.backgroundColor='#68B05B'" onmouseout="if(!this.disabled) this.style.backgroundColor='#459A34'">📤 Copy Selected (local → network)</button>
        <button type="submit" formaction="/apply_reverse" {"disabled" if not diffs_snapshot else ""} style="background: {('#C2C8CF' if not diffs_snapshot else '#0082BE')}; color: white; padding: 10px 15px; margin: 5px; border: none; border-radius: 3px; cursor: pointer; transition: background-color 0.15s ease;" onmouseover="if(!this.disabled) this.style.backgroundColor='#1C94D2'" onmouseout="if(!this.disabled) this.style.backgroundColor='#0082BE'">📥 Copy Selected (network → local)</button>
      </div>
      <div>
        <strong>Delete Operations:</strong><br>
        <button type="submit" formaction="/delete" name="location" value="local" {"disabled" if not diffs_snapshot else ""} style="background: {('#C2C8CF' if not diffs_snapshot else '#DB2115')}; color: white; padding: 10px 15px; margin: 5px; border: none; border-radius: 3px; cursor: pointer; transition: background-color 0.15s ease;" onmouseover="if(!this.disabled) this.style.backgroundColor='#F15B44'" onmouseout="if(!this.disabled) this.style.backgroundColor='#DB2115'" onclick="return confirm('⚠️ Delete selected files from LOCAL? This will create backups but cannot be undone!')">🗑️ Delete Selected (LOCAL)</button>
        <button type="submit" formaction="/delete" name="location" value="network" {"disabled" if not diffs_snapshot else ""} style="background: {('#C2C8CF' if not diffs_snapshot else '#EF8B22')}; color: white; padding: 10px 15px; margin: 5px; border: none; border-radius: 3px; cursor: pointer; transition: background-color 0.15s ease;" onmouseover="if(!this.disabled) this.style.backgroundColor='#FAAC58'" onmouseout="if(!this.disabled) this.style.backgroundColor='#EF8B22'" onclick="return confirm('⚠️ Delete selected files from NETWORK? This will create backups but cannot be undone!')">🗑️ Delete Selected (NETWORK)</button>
      </div>
    </div>
  </form>''' if diffs_snapshot else '<p style="color: #888;">Select folders above to see file comparison.</p>'}

  <div class="note">
    <p><strong>Available Local Folders:</strong> {len(local_folders)} ({", ".join(local_folders[:5])}{"..." if len(local_folders) > 5 else ""})</p>
    <p><strong>Available Network Departments:</strong> {len(network_departments)} ({", ".join(network_departments[:5])}{"..." if len(network_departments) > 5 else ""})</p>
    <p><strong>📦 Deployment Mode:</strong> Only shows files that exist on the network side, hiding local-only development files.</p>
    <p><strong>📁 Flatten Copy:</strong> Copies files directly to the destination root without recreating folder structure.</p>
    <p><strong>🚫 Smart Ignore:</strong> Auto-ignores common development files (.pyc, __pycache__, .git, .vscode, etc.)</p>
    <p><strong>Copy operations:</strong> Files can be copied in both directions - local ↔ network. Select files and choose the appropriate copy button.</p>
    <p><strong>Delete operation:</strong> All non-identical files can be selected for deletion from either local or network location.</p>
    <p><strong>Safety:</strong> All operations automatically create organized backups in {BACKUP_DIR} before modifying/deleting files.</p>
  </div>
</body>
</html>"""
    return Response(html, mimetype="text/html")

@app.route("/diff", methods=["GET"])
def show_diff():
    file_path = request.args.get("file", "").strip()
    
    with state_lock:
        local_folder = current_local_folder
        network_department = current_network_department
        network_project = current_network_project
    
    if not file_path or not local_folder or not network_department or not network_project:
        return Response("Error: Missing file or folder selection", status=400)
    
    local_full_path = os.path.join(LOCAL_ROOT, local_folder, file_path)
    network_full_path = os.path.join(NETWORK_ROOT, network_department, network_project, file_path)
    
    try:
        # Read both files
        local_content = ""
        network_content = ""
        
        if os.path.exists(local_full_path):
            with open(local_full_path, 'r', encoding='utf-8', errors='ignore') as f:
                local_content = f.read()
        
        if os.path.exists(network_full_path):
            with open(network_full_path, 'r', encoding='utf-8', errors='ignore') as f:
                network_content = f.read()
        
        # Generate side-by-side diff
        local_lines = local_content.splitlines()
        network_lines = network_content.splitlines()
        
        differ = difflib.HtmlDiff(wrapcolumn=80)
        diff_html = differ.make_file(
            network_lines, local_lines,
            fromdesc=f"Network: {network_department}/{network_project}/{file_path}",
            todesc=f"Local: {local_folder}/{file_path}",
            context=True,
            numlines=3
        )
        
        # Add some custom styling
        styled_diff = diff_html.replace(
            '<head>',
            '''<head>
            <style>
                body { font-family: 'Consolas', 'Monaco', monospace; margin: 20px; }
                .diff_header { background: #f8f9fa; padding: 10px; border-radius: 5px; margin-bottom: 10px; }
                table.diff { border-collapse: collapse; width: 100%; }
                .diff_add { background-color: #d4edda; }
                .diff_chg { background-color: #fff3cd; }
                .diff_sub { background-color: #f8d7da; }
                .back-link { 
                    display: inline-block; 
                    padding: 8px 15px; 
                    background: #007acc; 
                    color: white; 
                    text-decoration: none; 
                    border-radius: 3px; 
                    margin-bottom: 15px;
                }
            </style>'''
        )
        
        # Add back link
        back_link = f'<a href="/" class="back-link">← Back to Monitor</a>'
        styled_diff = styled_diff.replace('<body>', f'<body>{back_link}')
        
        return Response(styled_diff, mimetype="text/html")
        
    except Exception as e:
        return Response(f"Error reading files: {e}", status=500)

@app.route("/get_projects/<department>", methods=["GET"])
def get_projects(department):
    """AJAX endpoint to get projects for a specific department"""
    try:
        dept_path = os.path.join(NETWORK_ROOT, department)
        projects = get_subfolders(dept_path)
        return {"success": True, "projects": projects}
    except Exception as e:
        return {"success": False, "error": str(e)}, 500

@app.route("/compare", methods=["POST"])
def compare_folders():
    local_folder = request.form.get("local_folder", "").strip()
    network_department = request.form.get("network_department", "").strip()
    network_project = request.form.get("network_project", "").strip()
    
    # Update mode settings
    global deployment_mode, flatten_copy_mode
    deployment_mode = request.form.get("deployment_mode") == "on"
    flatten_copy_mode = request.form.get("flatten_copy_mode") == "on"
    
    if local_folder and network_department and network_project:
        rescan(local_folder, network_department, network_project)
    
    return redirect(url_for("index"))

@app.route("/toggle_modes", methods=["POST"])
def toggle_modes():
    """Handle mode toggle requests"""
    global deployment_mode, flatten_copy_mode
    deployment_mode = request.form.get("deployment_mode") == "on"
    flatten_copy_mode = request.form.get("flatten_copy_mode") == "on"
    
    # Re-scan with current folders to apply mode changes
    rescan()
    return redirect(url_for("index"))

@app.route("/rescan", methods=["POST"])
def rescan_now():
    rescan()
    return redirect(url_for("index"))

@app.route("/delete", methods=["POST"])
def delete_files():
    with state_lock:
        local_folder = current_local_folder
        network_department = current_network_department
        network_project = current_network_project
    
    if not local_folder or not network_department or not network_project:
        return Response("""<!doctype html>
<html><body style="font-family: Segoe UI, Arial, sans-serif; margin: 20px;">
  <h3>Error</h3>
  <p>No folders selected for comparison.</p>
  <a href="/">Back</a>
</body></html>""", mimetype="text/html")
    
    location = request.form.get("location", "").strip()
    if location not in ("local", "network"):
        return Response("Error: Invalid location specified", status=400)
    
    selected = request.form.getlist("path")
    if not selected:
        return Response("""<!doctype html>
<html><body style="font-family: Segoe UI, Arial, sans-serif; margin: 20px;">
  <h3>No Files Selected</h3>
  <p>Please select files to delete.</p>
  <a href="/" style="display: inline-block; margin-top: 15px; padding: 8px 15px; background: #007acc; color: white; text-decoration: none; border-radius: 3px;">← Back to Monitor</a>
</body></html>""", mimetype="text/html")
    
    # Delete selected files
    results = delete_selected_files(selected, local_folder, network_department, network_project, location)
    
    # Rescan after deletion
    rescan()
    
    # Result page
    location_display = location.upper()
    location_path = local_folder if location == 'local' else f"{network_department}/{network_project}"
    lines = "".join(f"<li style='color: {'green' if ok else 'red'};'>{'✓' if ok else '✗'} {msg}</li>" for ok, msg in results)
    
    return Response(f"""<!doctype html>
<html><body style="font-family: Segoe UI, Arial, sans-serif; margin: 20px;">
  <h2>Delete Results</h2>
  <p><strong>Location:</strong> {location_display} ({location_path})</p>
  <p style="color: #856404; background: #fff3cd; padding: 10px; border-radius: 5px;"><strong>Note:</strong> Deleted files have been backed up to {BACKUP_DIR} before deletion.</p>
  <ul>{lines}</ul>
  <a href="/" style="display: inline-block; margin-top: 15px; padding: 8px 15px; background: #007acc; color: white; text-decoration: none; border-radius: 3px;">← Back to Monitor</a>
</body></html>""", mimetype="text/html")

@app.route("/apply_reverse", methods=["POST"])
def apply_reverse_changes():
    with state_lock:
        local_folder = current_local_folder
        network_department = current_network_department
        network_project = current_network_project
    
    if not local_folder or not network_department or not network_project:
        return Response("""<!doctype html>
<html><body style="font-family: Segoe UI, Arial, sans-serif; margin: 20px;">
  <h3>Error</h3>
  <p>No folders selected for comparison.</p>
  <a href="/">Back</a>
</body></html>""", mimetype="text/html")
    
    selected = request.form.getlist("path")
    results = []
    for rel in selected:
        ok, msg = copy_network_to_local(rel, local_folder, network_department, network_project)
        results.append((ok, msg))
    
    # Rescan after apply
    rescan()
    
    # Result page
    if not results:
        lines = "<li>No files selected.</li>"
    else:
        lines = "".join(f"<li style='color: {'green' if ok else 'red'};'>{'✓' if ok else '✗'} {msg}</li>" for ok, msg in results)
    
    return Response(f"""<!doctype html>
<html><body style="font-family: Segoe UI, Arial, sans-serif; margin: 20px;">
  <h2>Reverse Copy Results</h2>
  <p><strong>From:</strong> {network_department}/{network_project} → {local_folder}</p>
  <ul>{lines}</ul>
  <a href="/" style="display: inline-block; margin-top: 15px; padding: 8px 15px; background: #007acc; color: white; text-decoration: none; border-radius: 3px;">← Back to Monitor</a>
</body></html>""", mimetype="text/html")

@app.route("/apply", methods=["POST"])
def apply_changes():
    with state_lock:
        local_folder = current_local_folder
        network_department = current_network_department
        network_project = current_network_project
    
    if not local_folder or not network_department or not network_project:
        return Response("""<!doctype html>
<html><body style="font-family: Segoe UI, Arial, sans-serif; margin: 20px;">
  <h3>Error</h3>
  <p>No folders selected for comparison.</p>
  <a href="/">Back</a>
</body></html>""", mimetype="text/html")
    
    selected = request.form.getlist("path")
    results = []
    for path_value in selected:
        # Parse encoded path: "remote_path|local_path" or just "path"
        if "|" in path_value:
            rel, local_rel = path_value.split("|", 1)
        else:
            rel, local_rel = path_value, None
            
        ok, msg = copy_local_to_network(rel, local_folder, network_department, network_project, local_rel)
        results.append((ok, msg))
    
    # Rescan after apply
    rescan()
    
    # Result page
    if not results:
        lines = "<li>No files selected.</li>"
    else:
        lines = "".join(f"<li style='color: {'green' if ok else 'red'};'>{'✓' if ok else '✗'} {msg}</li>" for ok, msg in results)
    
    return Response(f"""<!doctype html>
<html><body style="font-family: Segoe UI, Arial, sans-serif; margin: 20px;">
  <h2>Copy Results</h2>
  <p><strong>From:</strong> {local_folder} → {network_department}/{network_project}</p>
  <ul>{lines}</ul>
  <a href="/" style="display: inline-block; margin-top: 15px; padding: 8px 15px; background: #007acc; color: white; text-decoration: none; border-radius: 3px;">← Back to Monitor</a>
</body></html>""", mimetype="text/html")

def main():
    # Start with empty comparison - user will select folders via UI
    rescan("", "", "")
    t = threading.Thread(target=bg_scan_loop, daemon=True)
    t.start()
    
    print(f"Project Folder Monitor starting...")
    print(f"Local root: {LOCAL_ROOT}")
    print(f"Network root: {NETWORK_ROOT}")
    print(f"Web interface: http://{HOST}:{PORT}")
    
    try:
        # Use waitress in production if available
        from waitress import serve
        serve(app, host=HOST, port=PORT)
    except ImportError:
        app.run(host=HOST, port=PORT)

if __name__ == "__main__":
    # Validate root directories exist
    if not os.path.isdir(LOCAL_ROOT):
        print(f"WARNING: Local root directory not found: {LOCAL_ROOT}")
        print("Please update LOCAL_ROOT in the configuration section.")
    if not os.path.isdir(NETWORK_ROOT):
        print(f"WARNING: Network root directory not found: {NETWORK_ROOT}")
        print("Please update NETWORK_ROOT in the configuration section.")
    
    main()