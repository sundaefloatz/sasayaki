#!/usr/bin/env python3
"""Filter Creator10 streams by year (2023 and 2025) from the CSV catalog."""

import csv
import paths
from pathlib import Path

# Input CSV path
INPUT_CSV = Path(Path(paths.ROOT).joinpath('Creator10 クリエイター10','creator-Creator10_streams_with_thumbnails.csv'))

# Output files
OUTPUT_2023 = INPUT_CSV.parent / "creator-Creator10_streams_2023.csv"
OUTPUT_2025 = INPUT_CSV.parent / "creator-Creator10_streams_2025.csv"

def filter_streams_by_year(csv_path: Path, target_years: list[int]) -> dict[int, list[dict]]:
    """Read CSV and group streams by year."""
    streams_by_year = {year: [] for year in target_years}
    
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            # Extract year from stream_date (format: YYYY-MM-DD)
            date_str = row["stream_date"].strip()
            if not date_str:
                continue
            
            year = int(date_str.split("-")[0])
            if year in target_years:
                streams_by_year[year].append(row)
    
    return streams_by_year

def write_filtered_csv(streams: list[dict], output_path: Path) -> None:
    """Write filtered streams to a new CSV file."""
    if not streams:
        print(f"No streams found for output: {output_path}")
        return
    
    fieldnames = [
        "improved_name",
        "stream_date", 
        "tier",
        "stream_title",
        "stream_password",
        "stream_link",
        "thumbnail_url",
        "thumbnail_filename",
        "announcement_post",
        "recap_post",
        "recap_offset_days"
    ]
    
    with open(output_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        
        # Filter to only include selected fields
        for stream in streams:
            filtered_row = {k: v for k, v in stream.items() if k in fieldnames}
            writer.writerow(filtered_row)

def main():
    target_years = [2023, 2025]
    
    print(f"Reading streams from: {INPUT_CSV}")
    print(f"Target years: {target_years}")
    print("-" * 60)
    
    streams_by_year = filter_streams_by_year(INPUT_CSV, target_years)
    
    for year in target_years:
        streams = streams_by_year[year]
        
        if not streams:
            print(f"{year}: No streams found")
            continue
            
        # Basic stats
        tiers = set(s["tier"] for s in streams if s.get("tier"))
        
        print(f"{year}: {len(streams)} streams")
        print(f"  Tiers: {', '.join(sorted(tiers))}")
        
        # Date range
        dates = [s["stream_date"] for s in streams if s.get("stream_date")]
        if dates:
            first_date = min(dates)
            last_date = max(dates)
            print(f"  Period: {first_date} to {last_date}")
    
    # Write filtered CSVs for each year
    result_2023 = write_filtered_csv(streams_by_year[2023], OUTPUT_2023)
    result_2025 = write_filtered_csv(streams_by_year[2025], OUTPUT_2025)
    
    print("-" * 60)
    print(f"Output files created:")
    print(f"  • {OUTPUT_2023}")
    print(f"  • {OUTPUT_2025}")

if __name__ == "__main__":
    main()
