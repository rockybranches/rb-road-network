import io
import os
import polars as pl

# rb-road-network/scripts/fix_county_pop_csvs.py
# apply data munging to prepare county population CSVs

rb_data_path = os.getenv('RB_DATA')
cpop_path = os.path.join(rb_data_path, 'county_pop')

# Cell values treated as missing, besides empty cells (the markers
# pandas.read_csv treats as missing by default).
MISSING_VALUES = [
    '#N/A', '#N/A N/A', '#NA', '-1.#IND', '-1.#QNAN', '-NaN', '-nan',
    '1.#IND', '1.#QNAN', '<NA>', 'N/A', 'NA', 'NULL', 'NaN', 'None',
    'n/a', 'nan', 'null',
]


def list_csv_files():
    fpaths = [os.path.join(cpop_path, fn) for fn in os.listdir(cpop_path)]
    return fpaths


def without_blank_lines(fp):
    """Return the file's contents without its blank lines.

    polars reads an empty or whitespace-only line as a row of nulls, which
    would be saved back as a row of zeros. A blank line inside a quoted
    field is part of that field's text and is kept.
    """
    kept = io.BytesIO()
    in_quotes = False
    with open(fp, 'rb') as f:
        for line in f:
            if in_quotes or line.strip():
                kept.write(line)
            if line.count(b'"') % 2:
                in_quotes = not in_quotes
    kept.seek(0)
    return kept


def fix_df(df):
    """Clean one county population table that was read as all-text columns.

    Drops columns with a blank header (polars names repeats of one
    '_duplicated_N'; files saved by pandas have them as 'Unnamed: N'), fills
    missing cells with 0 and turns the year columns into whole numbers
    (fractions are cut off).
    """
    df = df.select([
        c for c in df.columns
        if c.strip() and not c.startswith('_duplicated_') and 'Unnamed:' not in c
    ])
    rcols = [k for k in df.columns if '20' in k]
    df = df.with_columns(pl.all().fill_null('0'))
    df = df.with_columns(
        pl.col(rcols).str.strip_chars().cast(pl.Float64).cast(pl.Int64)
    )
    return df


def load_fix_dfs():
    fpaths = list_csv_files()
    for fp in fpaths:
        print(f'loading {fp}...')
        df = pl.read_csv(
            without_blank_lines(fp), infer_schema_length=0, null_values=MISSING_VALUES
        )
        df = fix_df(df)
        df.write_csv(fp)
        print('...fixed and saved.')
    print('...done.')
    return fpaths


if __name__=='__main__':
    fpaths = load_fix_dfs()
    df_tmp = pl.read_csv(fpaths[0])
    print(df_tmp.head())
