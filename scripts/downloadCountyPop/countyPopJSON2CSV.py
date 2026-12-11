import csv
import sys
import json
import polars as pl

if __name__=='__main__':
    fname = sys.argv[1]
    print(f'input_fname={fname} ...')
    vals = []
    with open(fname, 'r') as fp:
        vals = json.load(fp)["valueRanges"][0]["values"]
    fname_out = fname.replace(".json", ".csv")
    # Cells are written as text exactly as they appear in the sheet. The
    # Sheets API leaves trailing empty cells off a row, so short rows are
    # padded to the header's width. Empty cells stay empty in the CSV.
    header = ["" if name is None else str(name) for name in vals[0]]
    rows = [
        [None if cell is None or cell == "" else str(cell) for cell in row]
        + [None] * (len(header) - len(row))
        for row in vals[1:]
    ]
    # The frame uses positional column names because a sheet's header can
    # repeat a name or leave cells blank; the real header is written first.
    df = pl.DataFrame(
        rows, schema={f"column_{i}": pl.String for i in range(len(header))}, orient="row"
    )
    with open(fname_out, "w", newline="", encoding="utf-8") as fp:
        csv.writer(fp, lineterminator="\n").writerow(header)
        fp.write(df.write_csv(include_header=False))
    print(f'...saved to {fname_out}\n')
