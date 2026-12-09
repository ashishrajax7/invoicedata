/**
 * ==============================================================================
 * GOOGLE APPS SCRIPT: Tax Report & Persistent ZIP Storage Automation Hub
 * ==============================================================================
 * Instructions to deploy or update:
 * 1. Open https://script.google.com/ and open your deployed project
 * 2. Select all code, replace with this entire file, and click Save (Floppy icon).
 * 3. If updating permanent-delete permissions for ZIP storage (bypasses Trash):
 *    - Either click "Services (+)" -> add "Drive API", OR select
 *      "authorizePermanentDeletePermissions" from the top function dropdown and click Run once.
 * 4. Click "Deploy" (top-right blue button) -> "Manage deployments" -> Click Edit (pencil icon)
 *    -> Under Version, select "New version" -> Click "Deploy".
 *
 * SETTING UP 9-HOUR AUTO-EXPIRY TRIGGER (Runs 24/7 on Google Cloud):
 * 1. On left sidebar in script.google.com, click "Triggers" (Alarm clock icon ⏰).
 * 2. Click "+ Add Trigger" (bottom right).
 * 3. Configure:
 *    - Choose which function to run: cleanupExpiredZipFiles
 *    - Choose which deployment should run: Head
 *    - Select event source: Time-driven
 *    - Select type of time based trigger: Hour timer
 *    - Select hour interval: Every hour
 * 4. Click Save. Any files/parties older than 9 hours are auto-deleted.
 * ==============================================================================
 */

function doPost(e) {
  try {
    var data = JSON.parse(e.postData.contents);
    var action = data.action || 'upload';
    var rootFolderId = data.root_folder_id || '1aFmrWvPx-0QHkIkhieB-a9F2r9Zi8OOu';

    var rootFolder = DriveApp.getFolderById(rootFolderId);

    if (action === 'ping') {
      return jsonResponse({
        success: true,
        message: 'Google Apps Script is connected & active!',
        user: Session.getActiveUser().getEmail()
      });
    }

    // ==========================================
    // 📊 TAX REPORT ACTIONS
    // ==========================================

    if (action === 'upload') {
      var reportType = normalizeReportTypeName(data.report_type);
      var platform = data.platform || 'MYNTRA';
      var month = (data.month || 'sep').toLowerCase();
      var filename = data.filename;
      var partyCode = data.party_code || '';
      var base64Content = data.content;

      var rtFolder = getOrCreateFolder(rootFolder, reportType);
      var platFolder = getOrCreateFolder(rtFolder, capitalizePlatform(platform));
      var monthFolder = getOrCreateFolder(platFolder, month);

      if (partyCode && partyCode !== 'NO DATA') {
        var escapedParty = String(partyCode).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        var partyRe = new RegExp(escapedParty + '[AMF]\\.(xlsx|xls|csv)$', 'i');
        var existingFiles = monthFolder.getFiles();
        var oldFolder = null;
        while (existingFiles.hasNext()) {
          var ef = existingFiles.next();
          var efName = ef.getName();
          if (!ef.isTrashed() && partyRe.test(efName) && efName !== filename) {
            if (!oldFolder) oldFolder = getOrCreateFolder(monthFolder, 'old');
            ef.moveTo(oldFolder);
          }
        }
      }

      var sameNameFiles = monthFolder.getFilesByName(filename);
      while (sameNameFiles.hasNext()) {
        sameNameFiles.next().setTrashed(true);
      }

      var decoded = Utilities.base64Decode(base64Content);
      var blob = Utilities.newBlob(decoded, data.mimetype || 'application/octet-stream', filename);
      var newFile = monthFolder.createFile(blob);

      // Enforce max 3 rolling months directly on Drive inside Sale/Return -> Platform
      var prunedMonths = enforceRolling3MonthsOnDrive(platFolder, month);

      return jsonResponse({
        success: true,
        file_id: newFile.getId(),
        file_url: newFile.getUrl(),
        filename: filename,
        report_type: reportType.toUpperCase(),
        pruned_months: prunedMonths
      });
    }

    if (action === 'rename') {
      var reportType = normalizeReportTypeName(data.report_type);
      var platform = data.platform || 'MYNTRA';
      var month = (data.month || 'sep').toLowerCase();
      var oldName = data.old_filename;
      var newName = data.new_filename;

      var rtFolder = findFolder(rootFolder, reportType, true);
      var platFolder = rtFolder ? findFolder(rtFolder, platform, true) : null;
      var monthFolder = platFolder ? findFolder(platFolder, month, true) : null;
      if (!monthFolder) {
        return jsonResponse({ success: true, renamed: 0 });
      }

      var files = monthFolder.getFilesByName(oldName);
      var count = 0;
      while (files.hasNext()) {
        var f = files.next();
        if (!f.isTrashed()) {
          f.setName(newName);
          count++;
        }
      }
      return jsonResponse({ success: true, renamed: count });
    }

    if (action === 'delete') {
      var reportType = normalizeReportTypeName(data.report_type);
      var platform = data.platform || 'MYNTRA';
      var month = (data.month || 'sep').toLowerCase();
      var filename = data.filename;
      var isOld = data.is_old || false;

      var rtFolder = findFolder(rootFolder, reportType, true);
      var platFolder = rtFolder ? findFolder(rtFolder, platform, true) : null;
      var monthFolder = platFolder ? findFolder(platFolder, month, true) : null;
      if (!monthFolder) {
        return jsonResponse({ success: true, deleted: 0 });
      }
      var targetFolder = isOld ? findFolder(monthFolder, 'old', true) : monthFolder;
      var deletedFiles = 0;
      if (targetFolder) {
        var files = targetFolder.getFilesByName(filename);
        while (files.hasNext()) {
          var f = files.next();
          if (!f.isTrashed()) {
            f.setTrashed(true);
            deletedFiles++;
          }
        }
        if (isOld) {
          var remOld = targetFolder.getFiles();
          var hasOldLeft = false;
          while (remOld.hasNext()) {
            if (!remOld.next().isTrashed()) { hasOldLeft = true; break; }
          }
          if (!hasOldLeft) {
            try { targetFolder.setTrashed(true); } catch (e) {}
          }
        }
      }

      // If month folder has no active files and no old files left, trash month folder too
      var hasActiveLeft = false;
      var mFilesIter = monthFolder.getFiles();
      while (mFilesIter.hasNext()) {
        if (!mFilesIter.next().isTrashed()) { hasActiveLeft = true; break; }
      }
      var hasOldFolderFiles = false;
      var oldSub = findFolder(monthFolder, 'old', true);
      if (oldSub) {
        var oFilesIter = oldSub.getFiles();
        while (oFilesIter.hasNext()) {
          if (!oFilesIter.next().isTrashed()) { hasOldFolderFiles = true; break; }
        }
      }
      if (!hasActiveLeft && !hasOldFolderFiles) {
        try { monthFolder.setTrashed(true); } catch (e) {}
      }

      return jsonResponse({ success: true, deleted: deletedFiles });
    }

    if (action === 'delete_all') {
      var reportType = normalizeReportTypeName(data.report_type);
      var platform = data.platform || 'MYNTRA';
      var month = (data.month || 'sep').toLowerCase();
      var includeOld = data.include_old !== false;

      var rtFolder = findFolder(rootFolder, reportType, true);
      var platFolder = rtFolder ? findFolder(rtFolder, platform, true) : null;
      var targetFolder = platFolder ? findFolder(platFolder, month, true) : null;
      if (!targetFolder) {
        return jsonResponse({ success: true, deleted_count: 0 });
      }

      var count = 0;
      var files = targetFolder.getFiles();
      while (files.hasNext()) {
        var mf = files.next();
        if (!mf.isTrashed()) {
          mf.setTrashed(true);
          count++;
        }
      }

      if (includeOld) {
        var oldFolder = findFolder(targetFolder, 'old', true);
        if (oldFolder) {
          var oldFiles = oldFolder.getFiles();
          while (oldFiles.hasNext()) {
            var ofile = oldFiles.next();
            if (!ofile.isTrashed()) {
              ofile.setTrashed(true);
              count++;
            }
          }
          try { oldFolder.setTrashed(true); } catch (e) {}
        }
        try {
          targetFolder.setTrashed(true);
        } catch (fErr) {}
      }

      return jsonResponse({ success: true, deleted_count: count });
    }

    if (action === 'get_drive_structure' || action === 'init_tax_folders') {
      var reportTypes = ['SALE', 'RETURN'];
      var platforms = ['AJIO', 'MYNTRA', 'FLIPKART'];

      // Ensure Sale & Return folders (and Ajio, Myntra, Flipkart subfolders) exist
      var saleRoot = getOrCreateFolder(rootFolder, 'Sale');
      var returnRoot = getOrCreateFolder(rootFolder, 'Return');
      for (var pi = 0; pi < platforms.length; pi++) {
        var capPlat = capitalizePlatform(platforms[pi]);
        var targetSalePlat = getOrCreateFolder(saleRoot, capPlat);
        getOrCreateFolder(returnRoot, capPlat);

        // Migrate any legacy root-level Ajio/Myntra/Flipkart folders into Sale/<Platform>
        var legacyPlat = findFolder(rootFolder, platforms[pi], true);
        if (legacyPlat) {
          try {
            var legMonths = legacyPlat.getFolders();
            while (legMonths.hasNext()) {
              var lm = legMonths.next();
              if (!lm.isTrashed()) {
                var targetMonth = getOrCreateFolder(targetSalePlat, lm.getName().toLowerCase());
                var lmFiles = lm.getFiles();
                while (lmFiles.hasNext()) {
                  var lf = lmFiles.next();
                  if (!lf.isTrashed()) lf.moveTo(targetMonth);
                }
                var lmOld = findFolder(lm, 'old', true);
                if (lmOld) {
                  var targetOld = getOrCreateFolder(targetMonth, 'old');
                  var oldFs = lmOld.getFiles();
                  while (oldFs.hasNext()) {
                    var of = oldFs.next();
                    if (!of.isTrashed()) of.moveTo(targetOld);
                  }
                }
                try { lm.setTrashed(true); } catch (e) {}
              }
            }
            legacyPlat.setTrashed(true);
          } catch (migErr) {}
        }
      }

      var rtResult = {};

      for (var rti = 0; rti < reportTypes.length; rti++) {
        var rtKey = reportTypes[rti];
        var rtFolder = rtKey === 'RETURN' ? returnRoot : saleRoot;
        var platMap = {};

        for (var i = 0; i < platforms.length; i++) {
          var plat = platforms[i];
          platMap[plat] = { months: {} };
          var pf = rtFolder ? findFolder(rtFolder, plat, true) : null;
          if (pf) {
            var monthFolders = pf.getFolders();
            while (monthFolders.hasNext()) {
              var mf = monthFolders.next();
              if (!mf.isTrashed()) {
                var mName = mf.getName().toLowerCase();
                var filesList = [];
                var oldFilesList = [];
                var mFiles = mf.getFiles();
                while (mFiles.hasNext()) {
                  var file = mFiles.next();
                  if (!file.isTrashed()) {
                    filesList.push({
                      id: file.getId(),
                      name: file.getName(),
                      size: file.getSize(),
                      updated_at: file.getLastUpdated().toISOString()
                    });
                  }
                }
                var oldSub = findFolder(mf, 'old', true);
                if (oldSub) {
                  var oFiles = oldSub.getFiles();
                  while (oFiles.hasNext()) {
                    var ofile = oFiles.next();
                    if (!ofile.isTrashed()) {
                      oldFilesList.push({
                        id: ofile.getId(),
                        name: ofile.getName(),
                        size: ofile.getSize(),
                        updated_at: ofile.getLastUpdated().toISOString()
                      });
                    }
                  }
                }
                if (filesList.length > 0 || oldFilesList.length > 0) {
                  platMap[plat].months[mName] = {
                    month: mName,
                    files_count: filesList.length,
                    files: filesList,
                    old_files_count: oldFilesList.length,
                    old_files: oldFilesList
                  };
                }
              }
            }
          }
        }
        rtResult[rtKey] = { platforms: platMap };
      }

      return jsonResponse({
        success: true,
        report_types: rtResult,
        platforms: rtResult.SALE.platforms
      });
    }

    // ==========================================
    // 📦 PERSISTENT ZIP STORAGE ACTIONS
    // ==========================================

    if (action === 'zip_upload_file') {
      var platform = data.platform || 'AJIO';
      var partyCode = String(data.party_code || 'UNKNOWN').trim();
      var category = data.category || 'od'; // 'od', 'details', 'summary', 'two_more_invoice'
      var filename = data.filename;
      var base64Content = data.content;

      // 1. Get or merge ZIP_STORAGE (Guarantees NO duplicate folders)
      var zipStorageFolder = getOrCreateZipStorageFolder(rootFolder);
      var platFolder = getOrCreateFolder(zipStorageFolder, capitalizePlatform(platform));
      var partyFolder = getOrCreateFolder(platFolder, partyCode);

      // 2. ALWAYS create all 4 standard folders for every party:
      getOrCreateFolder(partyFolder, 'od');
      getOrCreateFolder(partyFolder, 'details');
      getOrCreateFolder(partyFolder, 'summary');
      getOrCreateFolder(partyFolder, 'two_more_invoice');

      var catFolder = getOrCreateFolder(partyFolder, category);

      // Overwrite file if same name already exists in category folder (permanent delete)
      var sameNameFiles = catFolder.getFilesByName(filename);
      while (sameNameFiles.hasNext()) {
        permanentlyDeleteDriveItem(sameNameFiles.next());
      }

      var decoded = Utilities.base64Decode(base64Content);
      var blob = Utilities.newBlob(decoded, data.mimetype || 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', filename);
      var newFile = catFolder.createFile(blob);

      return jsonResponse({
        success: true,
        file_id: newFile.getId(),
        file_url: newFile.getUrl(),
        filename: filename,
        party_code: partyCode,
        platform: platform,
        category: category
      });
    }

    if (action === 'zip_save_registry') {
      var zipStorageFolder = getOrCreateZipStorageFolder(rootFolder);
      var regContent = typeof data.registry === 'string' ? data.registry : JSON.stringify(data.registry, null, 2);

      var regFile = writeZipRegistryFile(zipStorageFolder, regContent);
      return jsonResponse({ success: true, file_id: regFile.getId() });
    }

    if (action === 'zip_get_registry') {
      var zipStorageFolder = getOrCreateZipStorageFolder(rootFolder);
      if (!data.force_rebuild) {
        var fastRegFiles = zipStorageFolder.getFilesByName('registry.json');
        while (fastRegFiles.hasNext()) {
          var frf = fastRegFiles.next();
          if (!frf.isTrashed()) {
            try {
              var fastReg = JSON.parse(frf.getBlob().getDataAsString());
              if (fastReg && fastReg.platforms) {
                return jsonResponse({ success: true, registry: fastReg, fast_path: true });
              }
            } catch (e) {}
            break;
          }
        }
      }
      var syncedReg = buildAndSyncZipRegistryFromDrive(zipStorageFolder);
      return jsonResponse({ success: true, registry: syncedReg });
    }

    if (action === 'zip_download_file') {
      var fileId = data.file_id;
      var file = null;
      if (fileId) {
        try {
          file = DriveApp.getFileById(fileId);
        } catch (fe) {}
      }
      if (!file || file.isTrashed()) {
        file = null;
        var platform = data.platform || 'AJIO';
        var partyCode = String(data.party_code || '').trim();
        var category = data.category || 'od';
        var filename = data.filename;

        var zipStorageFolder = findFolder(rootFolder, 'ZIP_STORAGE', false);
        var platFolder = zipStorageFolder ? findFolder(zipStorageFolder, platform, true) : null;
        var partyFolder = platFolder ? findFolder(platFolder, partyCode, false) : null;
        var catFolder = partyFolder ? findFolder(partyFolder, category, true) : null;
        if (catFolder) {
          var fIter = catFolder.getFilesByName(filename);
          while (fIter.hasNext()) {
            var candFile = fIter.next();
            if (!candFile.isTrashed()) {
              file = candFile;
              break;
            }
          }
        }
      }

      if (!file || file.isTrashed()) {
        return jsonResponse({ success: false, error: 'File not found on Drive or expired' });
      }

      var b64 = Utilities.base64Encode(file.getBlob().getBytes());
      return jsonResponse({
        success: true,
        filename: file.getName(),
        content: b64,
        size: file.getSize(),
        mimetype: file.getMimeType()
      });
    }

    if (action === 'zip_clear_storage') {
      var platform = (data.platform || 'ALL').toString().trim().toUpperCase();

      // If ALL: Find and permanently delete ALL ZIP_STORAGE folders directly in rootFolder (deletes duplicates too!)
      if (!platform || platform === 'ALL') {
        var allZipFolders = rootFolder.getFoldersByName('ZIP_STORAGE');
        var deletedZipCount = 0;
        var allPerma = true;
        while (allZipFolders.hasNext()) {
          try {
            var zf = allZipFolders.next();
            if (!zf.isTrashed()) {
              var zDel = permanentlyDeleteDriveItem(zf);
              if (!zDel.ok) allPerma = false;
              deletedZipCount++;
            }
          } catch(e) {}
        }
        return jsonResponse({
          success: true,
          permanent_delete: deletedZipCount === 0 ? true : allPerma,
          message: 'ZIP_STORAGE (' + deletedZipCount + ' folders) permanently deleted from Google Drive'
        });
      }

      // If specific platform (e.g. 'AJIO', 'MYNTRA', 'FLIPKART'):
      var zipStorageFolder = getOrCreateZipStorageFolder(rootFolder);

      // Permanently delete any platform folder matching case-insensitively (e.g. 'Myntra', 'MYNTRA', 'myntra')
      var subFolders = zipStorageFolder.getFolders();
      var deletedSub = 0;
      var platPerma = true;
      while (subFolders.hasNext()) {
        var sf = subFolders.next();
        if (!sf.isTrashed() && sf.getName().toUpperCase() === platform) {
          try {
            var sDel = permanentlyDeleteDriveItem(sf);
            if (!sDel.ok) platPerma = false;
            deletedSub++;
          } catch(e) {}
        }
      }

      // Also clean platform entry in registry.json on Drive
      var regFiles = zipStorageFolder.getFilesByName('registry.json');
      if (regFiles.hasNext()) {
        var rf = regFiles.next();
        try {
          var reg = JSON.parse(rf.getBlob().getDataAsString());
          if (reg && reg.platforms && reg.platforms[platform]) {
            reg.platforms[platform] = { parties: {}, stats: { order_zips: 0, details_zips: 0, summary_zips: 0 } };
            rf.setContent(JSON.stringify(reg, null, 2));
          }
        } catch(e) {}
      }

      return jsonResponse({
        success: true,
        permanent_delete: deletedSub === 0 ? true : platPerma,
        message: 'Platform ' + platform + ' permanently deleted from Google Drive ZIP storage'
      });
    }

    if (action === 'zip_delete_party') {
      var platform = (data.platform || 'AJIO').toString().trim().toUpperCase();
      var partyCode = String(data.party_code || '').trim();
      var zipStorageFolder = getOrCreateZipStorageFolder(rootFolder);
      var pFolders = zipStorageFolder.getFolders();
      var deleted = false;
      var partyPerma = true;
      var deleteMethod = 'none';
      while (pFolders.hasNext()) {
        var pf = pFolders.next();
        if (!pf.isTrashed() && pf.getName().toUpperCase() === platform) {
          var partyIter = pf.getFoldersByName(partyCode);
          while (partyIter.hasNext()) {
            try {
              var partyFolderItem = partyIter.next();
              if (!partyFolderItem.isTrashed()) {
                var pDel = permanentlyDeleteDriveItem(partyFolderItem);
                if (!pDel.ok) partyPerma = false;
                deleteMethod = pDel.method;
                deleted = true;
              }
            } catch(e) {}
          }
        }
      }
      var regFiles = zipStorageFolder.getFilesByName('registry.json');
      if (regFiles.hasNext()) {
        var rf = regFiles.next();
        try {
          var reg = JSON.parse(rf.getBlob().getDataAsString());
          if (reg && reg.platforms && reg.platforms[platform] && reg.platforms[platform].parties) {
            delete reg.platforms[platform].parties[partyCode];
            rf.setContent(JSON.stringify(reg, null, 2));
          }
        } catch(e) {}
      }
      return jsonResponse({
        success: true,
        deleted: deleted,
        permanent_delete: deleted ? partyPerma : true,
        delete_method: deleteMethod,
        party_code: partyCode,
        message: 'Party ' + partyCode + ' permanently deleted from Google Drive'
      });
    }

    if (action === 'cleanup_expired_zip' || action === 'force_cleanup') {
      var cleanedCount = cleanupExpiredZipFiles(rootFolder);
      return jsonResponse({ success: true, message: 'Expired zip cleanup completed', deleted_count: cleanedCount });
    }

    return jsonResponse({ success: false, error: 'Unknown action: ' + action });

  } catch (err) {
    return jsonResponse({ success: false, error: err.toString() });
  }
}

function doGet(e) {
  return jsonResponse({
    success: true,
    message: 'Tax Report & ZIP Persistent Storage GAS Web App is running smoothly!',
    time: new Date().toISOString()
  });
}

/**
 * Ensures single unique folder under parent (auto-ignores and trashes duplicates)
 */
function getOrCreateFolder(parent, name) {
  var folders = parent.getFoldersByName(name);
  var chosen = null;
  while (folders.hasNext()) {
    var f = folders.next();
    if (!f.isTrashed()) {
      if (!chosen) {
        chosen = f;
      } else {
        // Trash redundant duplicate folder if empty or merge
        try {
          var files = f.getFiles();
          while (files.hasNext()) files.next().moveTo(chosen);
          var subs = f.getFolders();
          while (subs.hasNext()) subs.next().moveTo(chosen);
          f.setTrashed(true);
        } catch(e) {}
      }
    }
  }
  if (chosen) return chosen;
  return parent.createFolder(name);
}

/**
 * Handles ZIP_STORAGE specifically:
 * Prevents multiple ZIP_STORAGE folders from being created by race conditions.
 * If duplicate ZIP_STORAGE folders exist, merges all contents into primary and trashes duplicates!
 */
function getOrCreateZipStorageFolder(rootFolder) {
  var folders = rootFolder.getFoldersByName('ZIP_STORAGE');
  var primary = null;
  var duplicates = [];
  while (folders.hasNext()) {
    var f = folders.next();
    if (!f.isTrashed()) {
      if (!primary) {
        primary = f;
      } else {
        duplicates.push(f);
      }
    }
  }

  if (!primary) {
    return rootFolder.createFolder('ZIP_STORAGE');
  }

  // Merge any duplicate ZIP_STORAGE folders
  for (var i = 0; i < duplicates.length; i++) {
    var dup = duplicates[i];
    try {
      var subFolders = dup.getFolders();
      while (subFolders.hasNext()) {
        var sub = subFolders.next();
        if (!sub.isTrashed()) {
          var targetPlat = getOrCreateFolder(primary, sub.getName());
          var parties = sub.getFolders();
          while (parties.hasNext()) {
            var party = parties.next();
            if (!party.isTrashed()) {
              var targetParty = getOrCreateFolder(targetPlat, party.getName());
              var cats = party.getFolders();
              while (cats.hasNext()) {
                var cat = cats.next();
                if (!cat.isTrashed()) {
                  var targetCat = getOrCreateFolder(targetParty, cat.getName());
                  var files = cat.getFiles();
                  while (files.hasNext()) {
                    var file = files.next();
                    if (!file.isTrashed()) {
                      file.moveTo(targetCat);
                    }
                  }
                }
              }
            }
          }
        }
      }

      var looseFiles = dup.getFiles();
      while (looseFiles.hasNext()) {
        var lf = looseFiles.next();
        if (!lf.isTrashed()) {
          lf.moveTo(primary);
        }
      }
      permanentlyDeleteDriveItem(dup);
    } catch (mergeErr) {
      Logger.log('Note on duplicate folder cleanup: ' + mergeErr);
    }
  }

  return primary;
}

/**
 * Permanently deletes a Google Drive File or Folder (bypasses Trash completely).
 * Priority:
 *   1. Drive Advanced Service v3 (Drive.Files['delete'])
 *   2. Drive Advanced Service v2 (Drive.Files.remove)
 *   3. Google Drive REST API v3 DELETE via UrlFetchApp + ScriptApp.getOAuthToken()
 *   4. Fallback to item.setTrashed(true) only if permanent delete is unauthorized
 */
function permanentlyDeleteDriveItem(item) {
  if (!item) return { ok: false, method: 'none' };
  var itemId = null;
  try {
    itemId = item.getId();
  } catch (idErr) {
    return { ok: false, method: 'none' };
  }

  // 1 & 2. Try Apps Script Advanced Drive Service if enabled
  try {
    if (typeof Drive !== 'undefined' && Drive && Drive.Files) {
      if (typeof Drive.Files['delete'] === 'function') {
        try {
          Drive.Files['delete'](itemId, { supportsAllDrives: true });
        } catch (paramErr) {
          Drive.Files['delete'](itemId);
        }
        return { ok: true, method: 'drive_v3_service' };
      }
      if (typeof Drive.Files.remove === 'function') {
        try {
          Drive.Files.remove(itemId, { supportsAllDrives: true });
        } catch (paramErr2) {
          Drive.Files.remove(itemId);
        }
        return { ok: true, method: 'drive_v2_service' };
      }
    }
  } catch (advErr) {
    Logger.log('Advanced Drive permanent delete fallback for ' + itemId + ': ' + advErr);
  }

  // 3. Try Google Drive REST API v3 directly with OAuth token (no Advanced Service required)
  try {
    var token = ScriptApp.getOAuthToken();
    if (token) {
      var url = 'https://www.googleapis.com/drive/v3/files/' + encodeURIComponent(itemId) + '?supportsAllDrives=true';
      var resp = UrlFetchApp.fetch(url, {
        method: 'delete',
        headers: {
          Authorization: 'Bearer ' + token
        },
        muteHttpExceptions: true
      });
      var code = resp.getResponseCode();
      if (code === 200 || code === 204 || code === 404) {
        return { ok: true, method: 'drive_v3_rest' };
      }
      Logger.log('Drive REST permanent delete returned ' + code + ' for ' + itemId + ': ' + resp.getContentText());
    }
  } catch (restErr) {
    Logger.log('Drive REST permanent delete error for ' + itemId + ': ' + restErr);
  }

  // 4. Safe fallback to Trash if permanent delete permissions aren't granted yet
  try {
    item.setTrashed(true);
    return { ok: false, method: 'trash_fallback' };
  } catch (trashErr) {
    return { ok: false, method: 'failed' };
  }
}

/**
 * Optional one-time helper to run manually in the Apps Script editor
 * so Google grants OAuth permission for direct permanent Drive deletion.
 */
function authorizePermanentDeletePermissions() {
  var token = ScriptApp.getOAuthToken();
  var resp = UrlFetchApp.fetch('https://www.googleapis.com/drive/v3/about?fields=user', {
    method: 'get',
    headers: { Authorization: 'Bearer ' + token },
    muteHttpExceptions: true
  });
  Logger.log('Drive REST permanent-delete auth status: ' + resp.getResponseCode() + ' ' + resp.getContentText());
  return resp.getResponseCode();
}

/**
 * Ensures maximum 3 month folders exist under a platform folder on Google Drive.
 * Uses circular 12-month clustering to prune the oldest month(s) when a 4th month arrives.
 */
function enforceRolling3MonthsOnDrive(platFolder, protectedMonth) {
  if (!platFolder) return [];
  var MONTH_ORDER = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
  var prot = String(protectedMonth || '').trim().toLowerCase();

  var activeFolders = [];
  var iter = platFolder.getFolders();
  while (iter.hasNext()) {
    var f = iter.next();
    if (f.isTrashed()) continue;
    var nm = String(f.getName() || '').trim().toLowerCase();
    var mIdx = MONTH_ORDER.indexOf(nm);
    if (mIdx !== -1) {
      var upd = 0;
      try { upd = f.getLastUpdated().getTime(); } catch (e) {}
      activeFolders.push({ folder: f, name: nm, idx: mIdx, updatedMs: upd });
    }
  }

  if (activeFolders.length <= 3) return [];

  activeFolders.sort(function(a, b) {
    return a.idx - b.idx;
  });

  var k = activeFolders.length;
  var bestPos = 0;
  var bestGap = -1;
  var bestTs = 0;
  for (var i = 0; i < k; i++) {
    var nxt = activeFolders[(i + 1) % k];
    var gap = (nxt.idx - activeFolders[i].idx + 12) % 12;
    if (gap > bestGap || (gap === bestGap && nxt.updatedMs < bestTs)) {
      bestGap = gap;
      bestTs = nxt.updatedMs;
      bestPos = i;
    }
  }

  var ordered = [];
  for (var offset = 0; offset < k; offset++) {
    ordered.push(activeFolders[(bestPos + 1 + offset) % k]);
  }

  var pruned = [];
  var remaining = ordered.length;
  for (var j = 0; j < ordered.length && remaining > 3; j++) {
    var cand = ordered[j];
    if (prot && cand.name === prot) continue;
    try {
      cand.folder.setTrashed(true);
      pruned.push(cand.name);
      remaining--;
    } catch (e) {}
  }

  return pruned;
}

function normalizeReportTypeName(rt) {
  var up = String(rt || 'SALE').trim().toUpperCase();
  if (up.indexOf('RET') !== -1 || up.indexOf('CREDIT') !== -1 || up === 'CN') return 'Return';
  return 'Sale';
}

function capitalizePlatform(p) {
  var up = (p || '').toUpperCase();
  if (up === 'AJIO') return 'Ajio';
  if (up === 'MYNTRA') return 'Myntra';
  if (up === 'FLIPKART') return 'Flipkart';
  return p;
}

function jsonResponse(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function findFolder(parent, name, caseInsensitive) {
  if (!parent || !name) return null;
  if (!caseInsensitive) {
    var iter = parent.getFoldersByName(name);
    while (iter.hasNext()) {
      var f = iter.next();
      if (!f.isTrashed()) return f;
    }
    return null;
  }
  var targetUpper = String(name).trim().toUpperCase();
  var all = parent.getFolders();
  while (all.hasNext()) {
    var sub = all.next();
    if (!sub.isTrashed() && sub.getName().trim().toUpperCase() === targetUpper) {
      return sub;
    }
  }
  return null;
}

function writeZipRegistryFile(zipStorageFolder, regContent) {
  var existingReg = zipStorageFolder.getFilesByName('registry.json');
  var primary = null;
  while (existingReg.hasNext()) {
    var rf = existingReg.next();
    if (!rf.isTrashed() && !primary) {
      primary = rf;
    } else {
      try { permanentlyDeleteDriveItem(rf); } catch (e) {}
    }
  }
  if (primary) {
    primary.setContent(regContent);
    return primary;
  }
  return zipStorageFolder.createFile('registry.json', regContent, 'application/json');
}

function createEmptyZipRegistry() {
  return {
    last_updated: new Date().toISOString(),
    platforms: {
      AJIO: { parties: {}, stats: { order_zips: 0, details_zips: 0, summary_zips: 0 } },
      MYNTRA: { parties: {}, stats: { order_zips: 0, details_zips: 0, summary_zips: 0 } },
      FLIPKART: { parties: {}, stats: { order_zips: 0, details_zips: 0, summary_zips: 0 } }
    }
  };
}

function partyHasAnyActiveFiles(partyFolder) {
  var directFiles = partyFolder.getFiles();
  while (directFiles.hasNext()) {
    if (!directFiles.next().isTrashed()) return true;
  }
  var subFolders = partyFolder.getFolders();
  while (subFolders.hasNext()) {
    var sub = subFolders.next();
    if (sub.isTrashed()) continue;
    var subFiles = sub.getFiles();
    while (subFiles.hasNext()) {
      if (!subFiles.next().isTrashed()) return true;
    }
  }
  return false;
}

function isPartyEntryExpired(pEntry, partyFolder, nowMs, nineHoursMs) {
  if (pEntry) {
    var expStr = pEntry.expires_at || pEntry.updated_at || pEntry.uploaded_at;
    if (expStr) {
      var expMs = new Date(expStr).getTime();
      if (!isNaN(expMs)) {
        if (pEntry.expires_at) {
          return nowMs >= expMs;
        }
        return (nowMs - expMs) >= nineHoursMs;
      }
    }
  }
  try {
    var created = partyFolder.getDateCreated().getTime();
    var updated = partyFolder.getLastUpdated().getTime();
    if ((nowMs - created) >= nineHoursMs && (nowMs - updated) >= nineHoursMs) {
      return true;
    }
  } catch (e) {}
  return false;
}

/**
 * Rebuilds/merges registry.json by scanning live ZIP_STORAGE folders on Google Drive.
 * Guarantees full recovery after server sleep even if registry.json was stale or missing,
 * and trashes any expired or empty party code folders.
 */
function buildAndSyncZipRegistryFromDrive(zipStorageFolder) {
  var nowMs = new Date().getTime();
  var NINE_HOURS_MS = 9 * 60 * 60 * 1000;
  var EMPTY_GRACE_MS = 2 * 60 * 1000;
  var VALID_PLATS = ['AJIO', 'MYNTRA', 'FLIPKART'];

  var regData = null;
  var regFiles = zipStorageFolder.getFilesByName('registry.json');
  while (regFiles.hasNext()) {
    var rf = regFiles.next();
    if (!rf.isTrashed()) {
      try {
        regData = JSON.parse(rf.getBlob().getDataAsString());
      } catch (e) {
        regData = null;
      }
      break;
    }
  }

  if (!regData || typeof regData !== 'object' || !regData.platforms) {
    regData = createEmptyZipRegistry();
  }
  for (var vi = 0; vi < VALID_PLATS.length; vi++) {
    var vp = VALID_PLATS[vi];
    if (!regData.platforms[vp]) {
      regData.platforms[vp] = { parties: {}, stats: { order_zips: 0, details_zips: 0, summary_zips: 0 } };
    }
    if (!regData.platforms[vp].parties) {
      regData.platforms[vp].parties = {};
    }
    if (!regData.platforms[vp].stats) {
      regData.platforms[vp].stats = { order_zips: 0, details_zips: 0, summary_zips: 0 };
    }
  }

  var liveDriveParties = { AJIO: {}, MYNTRA: {}, FLIPKART: {} };
  var changed = false;

  var platformFolders = zipStorageFolder.getFolders();
  while (platformFolders.hasNext()) {
    var pf = platformFolders.next();
    if (pf.isTrashed()) continue;
    var pName = pf.getName().trim().toUpperCase();
    if (VALID_PLATS.indexOf(pName) === -1) continue;

    var partyFolders = pf.getFolders();
    while (partyFolders.hasNext()) {
      var partyFolder = partyFolders.next();
      if (partyFolder.isTrashed()) continue;
      var pCode = String(partyFolder.getName()).trim();
      var existingEntry = regData.platforms[pName].parties[pCode] || null;

      // Scan category subfolders for live files
      var foundFiles = { od: null, pr: null, two_more_invoice: null, details: null, summary: null };
      var newestFileMs = 0;
      var totalFilesCount = 0;

      var subFolders = partyFolder.getFolders();
      while (subFolders.hasNext()) {
        var sub = subFolders.next();
        if (sub.isTrashed()) continue;
        var catKey = sub.getName().trim().toLowerCase();
        var fIter = sub.getFiles();
        while (fIter.hasNext()) {
          var df = fIter.next();
          if (df.isTrashed()) continue;
          totalFilesCount++;
          var fUpdatedMs = df.getLastUpdated().getTime();
          if (fUpdatedMs > newestFileMs) newestFileMs = fUpdatedMs;

          if (foundFiles.hasOwnProperty(catKey) && !foundFiles[catKey]) {
            foundFiles[catKey] = {
              filename: df.getName(),
              size: df.getSize(),
              saved_at: new Date(fUpdatedMs).toISOString(),
              file_id: df.getId()
            };
          }
        }
      }

      // If party folder has no active files, permanently delete empty folder after grace period
      if (totalFilesCount === 0) {
        var pUpdatedMs = 0;
        try { pUpdatedMs = partyFolder.getLastUpdated().getTime(); } catch (e) {}
        if (!pUpdatedMs || (nowMs - pUpdatedMs) >= EMPTY_GRACE_MS) {
          try { permanentlyDeleteDriveItem(partyFolder); } catch (e) {}
        }
        if (existingEntry) {
          delete regData.platforms[pName].parties[pCode];
          changed = true;
        }
        continue;
      }

      // Check 9-hour expiry using registry timestamp or newest file timestamp
      var expired = false;
      if (existingEntry && (existingEntry.expires_at || existingEntry.updated_at || existingEntry.uploaded_at)) {
        expired = isPartyEntryExpired(existingEntry, partyFolder, nowMs, NINE_HOURS_MS);
      } else if (newestFileMs > 0 && (nowMs - newestFileMs) >= NINE_HOURS_MS) {
        expired = true;
      }

      if (expired) {
        try { permanentlyDeleteDriveItem(partyFolder); } catch (e) {}
        if (existingEntry) {
          delete regData.platforms[pName].parties[pCode];
          changed = true;
        }
        continue;
      }

      liveDriveParties[pName][pCode] = true;

      var baseTimeMs = newestFileMs || nowMs;
      var updatedIso = (existingEntry && existingEntry.updated_at) ? existingEntry.updated_at : new Date(baseTimeMs).toISOString();
      var uploadedIso = (existingEntry && existingEntry.uploaded_at) ? existingEntry.uploaded_at : updatedIso;
      var expiresIso = (existingEntry && existingEntry.expires_at) ? existingEntry.expires_at : new Date(baseTimeMs + NINE_HOURS_MS).toISOString();

      var merged = existingEntry ? existingEntry : {
        party_code: pCode,
        party_name: '',
        platform: pName,
        order_file_type: 'OD',
        order_file: null,
        od_file: null,
        pr_file: null,
        two_more_invoice: null,
        details_file: null,
        summary_file: null,
        uploaded_at: uploadedIso,
        updated_at: updatedIso,
        expires_at: expiresIso,
        expiry_hours: 9.0
      };

      if (foundFiles.od) {
        foundFiles.od.type = 'OD';
        merged.od_file = foundFiles.od;
        merged.order_file = foundFiles.od;
        merged.order_file_type = 'OD';
      } else if (foundFiles.pr) {
        foundFiles.pr.type = 'PR';
        merged.pr_file = foundFiles.pr;
        if (!merged.od_file) merged.order_file = foundFiles.pr;
      }
      if (foundFiles.two_more_invoice) merged.two_more_invoice = foundFiles.two_more_invoice;
      if (foundFiles.details) merged.details_file = foundFiles.details;
      if (foundFiles.summary) merged.summary_file = foundFiles.summary;

      if (!existingEntry) changed = true;
      regData.platforms[pName].parties[pCode] = merged;
    }
  }

  // Remove stale registry entries whose folders no longer exist in Drive
  for (var j = 0; j < VALID_PLATS.length; j++) {
    var pl = VALID_PLATS[j];
    var partiesMap = regData.platforms[pl].parties || {};
    var keys = Object.keys(partiesMap);
    for (var k = 0; k < keys.length; k++) {
      var code = keys[k];
      if (!liveDriveParties[pl][code]) {
        delete partiesMap[code];
        changed = true;
      }
    }
  }

  if (changed) {
    regData.last_updated = new Date().toISOString();
    try {
      writeZipRegistryFile(zipStorageFolder, JSON.stringify(regData, null, 2));
    } catch (e) {}
  }

  return regData;
}

/**
 * ==============================================================================
 * TIME-DRIVEN TRIGGER: 9-HOUR AUTO-EXPIRY FOR ZIP FILES (RUNS ON GOOGLE CLOUD)
 * ==============================================================================
 * Ultra-fast execution (< 5 seconds):
 * Checks all party folders against registry.json, 9-hour age, or emptiness.
 * Trashes expired or empty party code folders (e.g. 101, 509) along with all subfolders.
 */
function cleanupExpiredZipFiles(optRootFolder) {
  var rootFolderId = '1aFmrWvPx-0QHkIkhieB-a9F2r9Zi8OOu';
  // Time-based triggers pass an event object as the first argument; only use optRootFolder if it is a Drive Folder.
  var rootFolder = (optRootFolder && typeof optRootFolder.getFoldersByName === 'function')
    ? optRootFolder
    : DriveApp.getFolderById(rootFolderId);
  var zipStorageFolder = findFolder(rootFolder, 'ZIP_STORAGE', false);
  if (!zipStorageFolder) {
    return 0;
  }

  var now = new Date().getTime();
  var NINE_HOURS_MS = 9 * 60 * 60 * 1000; // 9 hours
  var EMPTY_GRACE_MS = 2 * 60 * 1000;     // 2 minutes grace for active uploads
  var deletedCount = 0;

  // 1. Read registry.json on Drive for exact expiry timestamps
  var regData = null;
  var regFile = null;
  var regFiles = zipStorageFolder.getFilesByName('registry.json');
  while (regFiles.hasNext()) {
    var candReg = regFiles.next();
    if (!candReg.isTrashed()) {
      regFile = candReg;
      try {
        regData = JSON.parse(regFile.getBlob().getDataAsString());
      } catch (e) {}
      break;
    }
  }

  // 2. Scan all platform folders
  var platformFolders = zipStorageFolder.getFolders();
  while (platformFolders.hasNext()) {
    var pf = platformFolders.next();
    if (pf.isTrashed()) continue;
    var pName = pf.getName().trim().toUpperCase();
    var partyFolders = pf.getFolders();

    while (partyFolders.hasNext()) {
      var partyFolder = partyFolders.next();
      if (partyFolder.isTrashed()) continue;
      var pCode = partyFolder.getName();
      var pEntry = (regData && regData.platforms && regData.platforms[pName] && regData.platforms[pName].parties)
        ? regData.platforms[pName].parties[pCode]
        : null;

      var isExpired = false;
      var hasFiles = partyHasAnyActiveFiles(partyFolder);

      // Delete party code folder if all files inside it/subfolders were deleted
      if (!hasFiles) {
        try {
          var folderAgeMs = now - partyFolder.getLastUpdated().getTime();
          if (folderAgeMs >= EMPTY_GRACE_MS) {
            isExpired = true;
          }
        } catch (emptyErr) {
          isExpired = true;
        }
      }

      if (!isExpired && pEntry) {
        isExpired = isPartyEntryExpired(pEntry, partyFolder, now, NINE_HOURS_MS);
      }

      // Priority 2: Fallback check folder created/updated dates (if no registry entry)
      if (!isExpired && !pEntry) {
        try {
          var created = partyFolder.getDateCreated().getTime();
          var updated = partyFolder.getLastUpdated().getTime();
          if ((now - created) >= NINE_HOURS_MS && (now - updated) >= NINE_HOURS_MS) {
            isExpired = true;
          }
        } catch (fErr) {}
      }

      // Permanently delete the entire party code folder (101, 509, etc.) and all its subfolders (bypass Trash)
      if (isExpired) {
        try {
          var delRes = permanentlyDeleteDriveItem(partyFolder);
          Logger.log('Deleted expired/empty party folder (' + delRes.method + '): ' + partyFolder.getName() + ' (' + pName + ')');
          deletedCount++;
          if (regData && regData.platforms && regData.platforms[pName] && regData.platforms[pName].parties) {
            delete regData.platforms[pName].parties[pCode];
          }
        } catch (delErr) {
          Logger.log('Error deleting party folder ' + pCode + ': ' + delErr);
        }
      }
    }
  }

  // 3. Save cleaned registry.json
  if (deletedCount > 0 && regFile && regData) {
    try {
      regData.last_updated = new Date().toISOString();
      regFile.setContent(JSON.stringify(regData, null, 2));
    } catch (saveErr) {}
  }

  Logger.log('cleanupExpiredZipFiles completed. Deleted ' + deletedCount + ' party folders.');
  return deletedCount;
}
