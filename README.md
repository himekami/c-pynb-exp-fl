# Export portal feature layers to file geodatabases

`export_feature_layers.py` exports the non-Esri feature layers of an ArcGIS Enterprise 11.2 portal to file geodatabases in a local folder. A CSV file lists the layers and the export status of each one.

## Requirements

- ArcGIS Pro 3.2. Run the script with its Python (`arcgispro-py3`, Python 3.9), which includes arcpy.
- A portal token, or a portal administrator account such as `portaladmin`. The script finds the feature layers that this user can see; an administrator sees every item in the portal.

## How it works

1. **Query the portal.** The script searches for the non-Esri Feature Service items and lists each service's layers. It saves one row per layer to a local CSV file, with the item name, item id, URL, owner, created date and last modified date. `--max-items N` limits the query to N items. Two kinds of item are left out:
   - **Owned by Esri:** items whose owner is `esri` or starts with `esri_`, the portal's built-in Esri accounts such as `esri_livingatlas` and `esri_boundaries`.
   - **Served by Esri:** feature layers whose service is at `*.arcgis.com`, `*.arcgisonline.com` or `*.esri.com`, such as Living Atlas layers, even when one of your users owns the item.
2. **Export from the CSV.** The script goes through the CSV and exports the layers one at a time, each to its own file geodatabase in its own folder inside the CSV's folder (see [File names](#file-names)). Feature layers are exported with `arcpy.conversion.ExportFeatures`, and tables (no geometry) with `arcpy.conversion.ExportTable`. `--sleep SECONDS` pauses between exports to throttle the run.
3. **Save the status.** After each layer, the script saves the export status (`DONE`, `FAILED`, ...) in the `status` column of the same CSV.
4. **Next runs.** When the CSV already exists, the script skips step 1. It reads the CSV to find the next layer to export, and skips the layers already exported.

## Running it

From the ArcGIS Pro Python Command Prompt:

```bat
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --token --sleep 2
```

The geodatabases are saved in the same folder as the CSV, `D:\exports` here, each layer in a folder of its own. Without `--csv-file`, the CSV is `feature_layers.csv` in the folder you run the script from, and the geodatabases go there too.

### Signing in

Use one of these:

- **A token:** `--token` on its own prompts for it, which keeps it out of the command history. You can also set it in the `PORTAL_TOKEN` environment variable. When it expires, the exports fail; run again with a new token to carry on.
- **A portal account such as portaladmin:** `--username portaladmin`. The script prompts for the password, or reads it from the `PORTAL_PASSWORD` environment variable. It gets a token from the portal's `generateToken`, and renews it when it has under 10 minutes left, so a long run doesn't stop part-way.

  ```bat
  python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --username portaladmin
  ```

  This works for built-in portal accounts only, not SAML or Windows (IWA) logins. The password is sent only to `generateToken`, only over HTTPS, and is never logged.

If the run stops part-way, for example from a closed window, a crash or an expired token, run the same command again. It carries on from the next layer that isn't exported yet.

To export only the items of some owners, or leave some owners out:

```bat
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --token --owner gis_admin,editor1
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --token --exclude-owner test_user
```

Owner names must match exactly; case is ignored. The owner filters, `--query` and `--max-items` apply to step 1 only. If the CSV already exists, step 1 is skipped and the script warns that the filters weren't used: add `--refresh` to query the portal again with them. With `--refresh`, layers of owners now filtered out drop out of the CSV; their exported geodatabases stay on disk.

To export only some rows of the CSV, select them by status and/or item id:

```bat
:: retry only the layers that failed
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --token --status FAILED

:: export two items again, even though they are DONE
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --token --item-id 9f2c...e1,4b7a...03 --status DONE

:: export what is left of one item (its DONE layers are skipped)
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --token --item-id 9f2c...e1
```

- **Combining them:** with both `--status` and `--item-id`, a row must match both.
- **Several values:** repeat the option or separate values with commas. Case is ignored.
- **Rows not selected** keep their status in the CSV, even `EXPORTING`, and aren't counted in the exit code.
- **Item ids not in the CSV** are listed in a warning; run with `--refresh` if they're new in the portal.

### Time limit per layer

```bat
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\exports\layers.csv --token --timeout 1800
```

An arcpy export can't be stopped part-way inside the script's own process, so with `--timeout` the exports run in a separate worker process:

- **Startup:** the worker starts once. It imports arcpy and signs in with the same token, which takes a few seconds and doesn't count towards the limit.
- **Exports:** each export is then sent to the worker. A renewed token (with `--username`) is passed on to it.
- **When a layer exceeds the limit:** the worker is stopped, and the layer is marked `FAILED` with the message `Timed out after N s ...`. A new worker starts for the next layer.
- **Leftovers:** the stopped export may leave a partial feature class or table in that layer's geodatabase. The next export of the layer overwrites it.
- **Retrying:** to retry the layers that timed out with a longer limit, run with `--status FAILED --timeout 7200`.

Without `--timeout`, exports run in the main process with no limit, as before.

The script's own portal requests (sign-in, `generateToken`, the step 1 search and listing each service's layers) each time out after 120 seconds, whether or not `--timeout` is set.

To try it on a few items first:

```bat
python export_feature_layers.py --portal-url https://gis.example.com/portal --csv-file D:\test\layers.csv --token --max-items 5
```

### Options

| Option | Default | Purpose |
|---|---|---|
| `--portal-url URL` | required | Portal URL |
| `--token [TOKEN]` | `PORTAL_TOKEN`, else a prompt | Sign in with a portal token |
| `--username USER` | | Sign in with this account instead, e.g. `portaladmin` |
| `--password PASSWORD` | `PORTAL_PASSWORD`, else a prompt | Password for `--username`. Avoid this on shared machines: it stays in the command history. |
| `--token-minutes MIN` | `120` | With `--username`: how long each generated token lasts |
| `--token-referer` | the portal URL | Referer the token was (or is) generated for |
| `--token-expiry` | 60 minutes from now (`PORTAL_TOKEN_EXPIRY`) | Epoch seconds or milliseconds, or `+MIN` |
| `--csv-file PATH` (or `--csv`) | `feature_layers.csv` in the current folder | Name and path of the reference CSV of layers and statuses, e.g. `D:\exports\layers.csv`. The geodatabases are saved in the same folder. A missing folder is created. Use the same path on every run so the script can carry on from it. |
| `--max-items N` | all | Step 1: save at most N non-Esri items |
| `--owner USER[,USER...]` | every owner | Step 1: only items owned by these users. Repeat the option or separate names with commas. |
| `--exclude-owner USER[,USER...]` | | Step 1: leave out items owned by these users |
| `--query TERMS` | | Step 1: extra portal search terms, e.g. `tags:"parcels"` |
| `--timeout SECONDS` | `0` (no limit) | Step 2: longest time one layer's export may take. When it is exceeded, the export is stopped, the layer is marked `FAILED` and the run moves on to the next layer. |
| `--sleep SECONDS` | `0` | Step 2: pause between exports. Fractions are allowed. |
| `--status STATUS[,STATUS...]` | all | Step 2: export only the rows with these statuses: `PENDING`, `EXPORTING`, `DONE`, `FAILED`. `DONE` exports those rows again. |
| `--item-id ID[,ID...]` | all | Step 2: export only the rows of these portal item ids |
| `--query-only` | | Run step 1 only: save the CSV and export nothing |
| `--refresh` | | Run step 1 again although the CSV exists, to pick up new layers. Layers already `DONE` stay done. |
| `--force` | | Export again the layers already exported |
| `--no-verify-ssl` | | Skip HTTPS certificate checks, for a portal with a self-signed certificate |
| `--log-file PATH` | the CSV's path with `.log`, e.g. `D:\exports\layers.log` | Log file that gets a copy of everything written to the console. Appended to on every run. |
| `-v` | | More detail on the console and in the log file |

Exit code: `0` when every layer exported or was skipped, `1` when any layer failed, `2` when arcpy is missing, `3` when sign-in failed, `4` when a portal request failed (including renewing the token), `5` when the CSV can't be read, `6` on an unexpected error (its traceback is in the log file), `130` when stopped with Ctrl+C.

## The log file

Everything the script writes to stdout and stderr shows on the console and is also saved to a log file. By default the log file sits next to the CSV with the extension `.log`, for example `D:\exports\layers.log`. Use `--log-file` to put it somewhere else.

- **Kept across runs:** each run is appended, between a `run started` line (with the command line) and a `run ended` line, so the file keeps the history of a resumed export.
- **What's in it:** sign-in, the step 1 query, each export with its result, errors from arcpy, anything printed to the console, the exit code, and the full traceback of an unexpected error. `-v` adds more detail.
- **What's left out:** tokens and passwords. Their values are replaced with `***` in the recorded command line.

## The CSV

There is one row per layer. An item with several layers has several rows, and each one repeats the item's details.

| Column | Filled by | Meaning |
|---|---|---|
| `progress` | step 1 | The row's position, e.g. `12/340` |
| `status` | steps 1–3 | `PENDING`, `EXPORTING`, `DONE`, `FAILED` or `SKIPPED` |
| `item_name` | step 1 | The item's title |
| `item_id` | step 1 | The portal item id |
| `item_url` | step 1 | The item's service URL |
| `owner` | step 1 | The item's owner |
| `created`, `modified` | step 1 | The item's created and last modified dates (local time) |
| `layer_name`, `layer_id`, `layer_url` | step 1 | The layer within the service |
| `layer_type` | step 1 | `Feature Layer` or `Table` |
| `filename` | step 1 | The file geodatabase's name, e.g. `Parcels.gdb` |
| `path` | steps 1–2 | Full path of the feature class or table in it, e.g. `D:\exports\Parcels\Parcels.gdb\Parcels` |
| `feature_count` | step 2 | Rows in the exported feature class or table |
| `message` | step 2 | The error for a `FAILED` row, or the reason for a `SKIPPED` row |
| `updated_at` | step 2 | When the status last changed |

How each status is handled on the next run:

| Status | Next run |
|---|---|
| `DONE`, feature class or table exists | skipped |
| `DONE`, feature class or table missing | exported again |
| `PENDING` | exported |
| `EXPORTING` (the run was interrupted during this layer) | exported again |
| `FAILED` | retried |
| `SKIPPED` | left alone |

- **`SKIPPED`:** an item with no service URL. Group layers aren't listed; their sublayers are.
- **CSVs from the shapefile version:** rows not yet exported are moved to geodatabases automatically. Layers already `DONE` stay as the shapefiles they were. Tables that version marked `SKIPPED` are picked up by one run with `--refresh`.
- **Redo a layer:** set its status to `PENDING` in the CSV.
- **Services that couldn't be listed:** if a service's layers couldn't be listed in step 1, its row has no layer URL. Only `--refresh` can retry it.
- **Locked file:** on Windows, if the CSV is open in Excel when the script saves, the statuses go to `feature_layers.csv.tmp` until you close Excel.

## File names

Each layer is exported to its own folder and file geodatabase, with the folder, geodatabase and feature class all named alike:

```
D:\exports\
  layers.csv
  Parcels\
    Parcels.gdb\        feature class Parcels
  Roads_Rails_Roads\
    Roads_Rails_Roads.gdb\   feature class Roads_Rails_Roads
  Roads_Rails_Owners\
    Roads_Rails_Owners.gdb\  table Roads_Rails_Owners
```

The name is `<item name>_<layer name>`. A service with one layer of the same name as the item is just `<item name>`. Characters other than letters, digits and `_` become `_`. If two layers would get the same name, the later one gets `_2`, `_3` and so on, so every folder is unique too.

A feature class name that the geodatabase doesn't accept, such as one starting with a digit, is fixed with `arcpy.ValidateTableName` (`2024_Floods` becomes `T2024_Floods`). The CSV's `path` records the name actually used.

Layers a CSV already marks `DONE` keep the path recorded in it.

## Tests

The tests use a fake arcpy and a fake portal, so they run without ArcGIS:

```bash
python -m unittest discover -s tests
```
