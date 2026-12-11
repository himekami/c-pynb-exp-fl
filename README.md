# Export portal feature layers to shapefiles

`export_feature_layers.py` exports every feature layer in an ArcGIS Enterprise 11.2 portal to shapefiles in a local folder. A CSV file tracks the progress and status of each layer.

## Requirements

- ArcGIS Pro 3.2. Run the script with its Python (`arcgispro-py3`, Python 3.9), which includes arcpy.
- A portal token for a user who can see the layers. The script exports every Feature Service item that user can see.

## Running it

From the ArcGIS Pro Python Command Prompt:

```bat
python export_feature_layers.py --portal-url https://gis.example.com/portal --out-dir D:\exports --token
```

`--token` on its own prompts for the token, which keeps it out of the command history. You can also set it in the `PORTAL_TOKEN` environment variable:

```bat
set PORTAL_TOKEN=<token>
python export_feature_layers.py --portal-url https://gis.example.com/portal --out-dir D:\exports
```

What the script does:

1. Checks the token with the portal, then signs arcpy in with it (`arcpy.SignInToPortal` with `token`, `token_referer` and `token_expiry`).
2. Searches the portal for Feature Service items and lists each service's layers. Every layer gets a row in the progress CSV.
3. Exports the layers one at a time with `arcpy.conversion.ExportFeatures`, one shapefile per layer. When a layer fails, the script records the error and moves on to the next one.

### Options

| Option | Default | Purpose |
|---|---|---|
| `--portal-url URL` | required | Portal URL |
| `--out-dir DIR` | required | Folder for the shapefiles (created if missing) |
| `--token [TOKEN]` | `PORTAL_TOKEN`, else a prompt | Portal token |
| `--token-referer` | the portal URL | Referer the token was generated for. Set it if the token was generated for a specific referer. |
| `--token-expiry` | 60 minutes from now (`PORTAL_TOKEN_EXPIRY`) | Epoch seconds or milliseconds, or `+MIN` |
| `--csv FILE` | `export_progress.csv` in `--out-dir` | Progress CSV |
| `--owner USER` | | Only items owned by this user |
| `--query TERMS` | | Extra portal search terms, e.g. `tags:"parcels"` |
| `--sleep SECONDS` | `0` | Pause between exports to throttle portal access |
| `--list-only` | | Write the layer list to the CSV and export nothing |
| `--force` | | Export again the layers an earlier run already exported |
| `--no-verify-ssl` | | Skip HTTPS certificate checks, for a portal with a self-signed certificate |
| `-v` | | More logging |

Exit code: `0` when every layer exported or was skipped, `1` when any layer failed, `2` when arcpy is missing, `3` when sign-in failed, `4` when the portal search failed.

## The progress CSV

The script writes one row per layer, and rewrites the file after every layer.

| Column | Meaning |
|---|---|
| `progress` | The row's position in the run, e.g. `12/340` |
| `status` | `PENDING`, `EXPORTING`, `DONE`, `FAILED` or `SKIPPED` |
| `layer_name` | The layer's name in the service |
| `item_id` | The portal item id |
| `filename` | The shapefile name |
| `path` | The shapefile's full path |
| `item_title`, `layer_id`, `layer_url` | Where the layer came from |
| `feature_count` | Features in the exported shapefile |
| `message` | The error for a `FAILED` row, or the reason for a `SKIPPED` row |
| `updated_at` | When the row last changed |

- **Resuming:** run the same command again. Layers that are `DONE` and still have their shapefile are skipped. The rest are exported, keeping the same file names.
- **`SKIPPED`:** a non-spatial table (a shapefile needs geometry). Group layers aren't listed; their sublayers are.
- **`EXPORTING`:** a run stopped while it was exporting this layer. The next run exports it again.
- **Locked file:** on Windows, if the CSV is open in Excel when the script saves, the progress goes to `export_progress.csv.tmp` until you close Excel.

## File names

Each shapefile is named `<item title>_<layer name>.shp`. A service with one layer of the same name as the item is just `<item title>.shp`. Characters other than letters, digits and `_` become `_`. If two layers would get the same name, the later one gets `_2`, `_3` and so on.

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
