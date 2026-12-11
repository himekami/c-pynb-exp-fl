# Export portal feature layers to shapefiles

`export_feature_layers.py` exports the feature layers of an ArcGIS Enterprise 11.2 portal to shapefiles in a local folder. A CSV file lists the layers and the export status of each one.

## Requirements

- ArcGIS Pro 3.2. Run the script with its Python (`arcgispro-py3`, Python 3.9), which includes arcpy.
- A portal token. The script finds the feature layers that the token's user can see.

## How it works

1. **Query the portal.** The script searches for all Feature Service items and lists each service's layers. It saves one row per layer to a local CSV file, with the item name, item id, URL, owner, created date and last modified date. `--max-items N` limits the query to N items.
2. **Export from the CSV.** The script goes through the CSV and exports the layers one at a time with `arcpy.conversion.ExportFeatures`, one shapefile per layer. `--sleep SECONDS` pauses between exports to throttle the run.
3. **Save the status.** After each layer, the script saves the export status (`DONE`, `FAILED`, ...) in the `status` column of the same CSV.
4. **Next runs.** When the CSV already exists, the script skips step 1. It reads the CSV to find the next layer to export, and skips the layers already exported.

## Running it

From the ArcGIS Pro Python Command Prompt:

```bat
python export_feature_layers.py --portal-url https://gis.example.com/portal --out-dir D:\exports --token --sleep 2
```

`--token` on its own prompts for the token, which keeps it out of the command history. You can also set it in the `PORTAL_TOKEN` environment variable.

If the run stops part-way, for example from a closed window, a crash or an expired token, run the same command again. It carries on from the next layer that isn't exported yet.

To try it on a few items first:

```bat
python export_feature_layers.py --portal-url https://gis.example.com/portal --out-dir D:\test --token --max-items 5
```

### Options

| Option | Default | Purpose |
|---|---|---|
| `--portal-url URL` | required | Portal URL |
| `--out-dir DIR` | required | Folder for the shapefiles (created if missing) |
| `--token [TOKEN]` | `PORTAL_TOKEN`, else a prompt | Portal token |
| `--token-referer` | the portal URL | Referer the token was generated for. Set it if the token was generated for a specific referer. |
| `--token-expiry` | 60 minutes from now (`PORTAL_TOKEN_EXPIRY`) | Epoch seconds or milliseconds, or `+MIN` |
| `--csv-file PATH` (or `--csv`) | `feature_layers.csv` in `--out-dir` | Name and path of the reference CSV of layers and statuses, e.g. `D:\work\layers.csv`. A name without a folder goes in the current folder; a missing folder is created. Use the same path on every run so the script can carry on from it. |
| `--max-items N` | all | Step 1: query at most N items |
| `--owner USER` | | Step 1: only items owned by this user |
| `--query TERMS` | | Step 1: extra portal search terms, e.g. `tags:"parcels"` |
| `--sleep SECONDS` | `0` | Step 2: pause between exports. Fractions are allowed. |
| `--query-only` | | Run step 1 only: save the CSV and export nothing |
| `--refresh` | | Run step 1 again although the CSV exists, to pick up new layers. Layers already `DONE` stay done. |
| `--force` | | Export again the layers already exported |
| `--no-verify-ssl` | | Skip HTTPS certificate checks, for a portal with a self-signed certificate |
| `-v` | | More logging |

Exit code: `0` when every layer exported or was skipped, `1` when any layer failed, `2` when arcpy is missing, `3` when sign-in failed, `4` when the portal query failed, `5` when the CSV can't be read.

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
| `filename`, `path` | step 1 | The shapefile's name and full path |
| `feature_count` | step 2 | Features in the exported shapefile |
| `message` | step 2 | The error for a `FAILED` row, or the reason for a `SKIPPED` row |
| `updated_at` | step 2 | When the status last changed |

How each status is handled on the next run:

| Status | Next run |
|---|---|
| `DONE`, shapefile on disk | skipped |
| `DONE`, shapefile missing | exported again |
| `PENDING` | exported |
| `EXPORTING` (the run was interrupted during this layer) | exported again |
| `FAILED` | retried |
| `SKIPPED` | left alone |

- **`SKIPPED`:** a non-spatial table, since a shapefile needs geometry. Group layers aren't listed; their sublayers are.
- **Redo a layer:** set its status to `PENDING` in the CSV.
- **Services that couldn't be listed:** if a service's layers couldn't be listed in step 1, its row has no layer URL. Only `--refresh` can retry it.
- **Locked file:** on Windows, if the CSV is open in Excel when the script saves, the statuses go to `feature_layers.csv.tmp` until you close Excel.

## File names

Each shapefile is named `<item name>_<layer name>.shp`. A service with one layer of the same name as the item is just `<item name>.shp`. Characters other than letters, digits and `_` become `_`. If two layers would get the same name, the later one gets `_2`, `_3` and so on.

## Shapefile limits to know about

- Field names are cut to 10 characters.
- Text fields hold up to 254 characters.
- Each file is limited to 2 GB.
- Null values are lost in numeric and date fields.
- Dates have no time part.
- Attachments, domains and subtypes are not exported.

A layer too big for a shapefile ends as `FAILED` with arcpy's message.

## Tests

The tests use a fake arcpy and a fake portal, so they run without ArcGIS:

```bash
python -m unittest discover -s tests
```
