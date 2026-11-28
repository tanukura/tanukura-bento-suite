#!/usr/bin/env python3
"""Convert tanukura-hanko-only.svg to PNG with solid black background."""

import subprocess
import sys
from pathlib import Path

def main():
    assets_dir = Path(__file__).resolve().parent
    svg_path = str(assets_dir / "tanukura-hanko-only.svg")
    output_path = str(assets_dir / "tanukura-hanko-black.png")
    
    # Use ImageMagick's convert command for SVG to PNG conversion
    cmd = [
        "convert",
        svg_path,
        output_path
    ]
    
    try:
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True
        )
        
        print(f" Conversion successful!")
        print(f"   Input:  {svg_path}")
        print(f"   Output: {output_path}")
        print(f"   Command: {' '.join(cmd)}")
    except subprocess.CalledProcessError as e:
        print(f" Conversion failed: {e.stderr}")
        sys.exit(1)

if __name__ == "__main__":
    main()
