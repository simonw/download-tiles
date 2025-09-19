import asyncio
import aiohttp
import aiofiles
import click
import gzip
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import struct
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Tuple, Optional, Dict, Set
import tempfile

APPLICATION_ID = 0x4D504258
DEFAULT_TILES_URL = "http://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
DEFAULT_ATTRIBUTION = "© OpenStreetMap contributors"

# Performance tuning constants
MAX_CONCURRENT_DOWNLOADS = 50
MAX_RETRIES = 3
RETRY_DELAY = 0.1
REQUEST_TIMEOUT = 30
CHUNK_SIZE = 8192
DB_BATCH_SIZE = 1000
CONNECTION_POOL_SIZE = 100

class TileCoordinate:
    def __init__(self, x: int, y: int, z: int):
        self.x = x
        self.y = y  
        self.z = z
        
    def __hash__(self):
        return hash((self.x, self.y, self.z))
        
    def __eq__(self, other):
        return self.x == other.x and self.y == other.y and self.z == other.z

class ProgressTracker:
    def __init__(self, total_tiles: int):
        self.total_tiles = total_tiles
        self.downloaded = 0
        self.failed = 0
        self.cached = 0
        self.start_time = time.time()
        self.last_update = 0
        
    def update(self, downloaded=0, failed=0, cached=0):
        self.downloaded += downloaded
        self.failed += failed
        self.cached += cached
        
        now = time.time()
        if now - self.last_update >= 1.0:  # Update every second
            self.print_progress()
            self.last_update = now
            
    def print_progress(self):
        completed = self.downloaded + self.failed + self.cached
        if completed == 0:
            return
            
        percent = (completed / self.total_tiles) * 100
        elapsed = time.time() - self.start_time
        rate = completed / elapsed if elapsed > 0 else 0
        eta = (self.total_tiles - completed) / rate if rate > 0 else 0
        
        print(f"\rProgress: {completed}/{self.total_tiles} ({percent:.1f}%) | "
              f"Downloaded: {self.downloaded} | Cached: {self.cached} | "
              f"Failed: {self.failed} | Rate: {rate:.1f} tiles/s | "
              f"ETA: {int(eta)}s", end='', flush=True)

class FastTileDownloader:
    def __init__(self, 
                 tiles_url: str,
                 tiles_subdomains: List[str],
                 user_agent: str,
                 cache_dir: Optional[str] = None,
                 max_concurrent: int = MAX_CONCURRENT_DOWNLOADS):
        self.tiles_url = tiles_url
        self.tiles_subdomains = tiles_subdomains
        self.user_agent = user_agent
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.max_concurrent = max_concurrent
        self.session = None
        self.semaphore = None
        
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            
    async def __aenter__(self):
        connector = aiohttp.TCPConnector(
            limit=CONNECTION_POOL_SIZE,
            limit_per_host=self.max_concurrent,
            ttl_dns_cache=3600,
            use_dns_cache=True,
            keepalive_timeout=30,
            enable_cleanup_closed=True
        )
        
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
        headers = {'User-Agent': self.user_agent}
        
        self.session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers=headers
        )
        
        self.semaphore = asyncio.Semaphore(self.max_concurrent)
        return self
        
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.session:
            await self.session.close()
            
    def get_tile_url(self, tile: TileCoordinate) -> str:
        import random
        subdomain = random.choice(self.tiles_subdomains)
        return self.tiles_url.format(s=subdomain, x=tile.x, y=tile.y, z=tile.z)
        
    def get_cache_path(self, tile: TileCoordinate) -> Optional[Path]:
        if not self.cache_dir:
            return None
        return self.cache_dir / f"{tile.z}" / f"{tile.x}" / f"{tile.y}.png"
        
    async def get_cached_tile(self, tile: TileCoordinate) -> Optional[bytes]:
        cache_path = self.get_cache_path(tile)
        if not cache_path or not cache_path.exists():
            return None
            
        try:
            async with aiofiles.open(cache_path, 'rb') as f:
                return await f.read()
        except Exception:
            return None
            
    async def cache_tile(self, tile: TileCoordinate, data: bytes):
        cache_path = self.get_cache_path(tile)
        if not cache_path:
            return
            
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(cache_path, 'wb') as f:
                await f.write(data)
        except Exception as e:
            logging.debug(f"Failed to cache tile {tile.z}/{tile.x}/{tile.y}: {e}")
            
    async def download_tile(self, tile: TileCoordinate) -> Tuple[TileCoordinate, Optional[bytes], str]:
        # Check cache first
        cached_data = await self.get_cached_tile(tile)
        if cached_data:
            return tile, cached_data, 'cached'
            
        async with self.semaphore:
            url = self.get_tile_url(tile)
            
            for attempt in range(MAX_RETRIES):
                try:
                    async with self.session.get(url) as response:
                        if response.status == 200:
                            data = await response.read()
                            # Cache the tile
                            await self.cache_tile(tile, data)
                            return tile, data, 'downloaded'
                        elif response.status == 404:
                            # Tile doesn't exist at this zoom level
                            return tile, None, 'not_found'
                        else:
                            logging.warning(f"HTTP {response.status} for {url}")
                            
                except asyncio.TimeoutError:
                    logging.warning(f"Timeout downloading {url} (attempt {attempt + 1})")
                except Exception as e:
                    logging.warning(f"Error downloading {url} (attempt {attempt + 1}): {e}")
                    
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(RETRY_DELAY * (2 ** attempt))
                    
            return tile, None, 'failed'

class OptimizedMBTilesBuilder:
    def __init__(self, filepath: str):
        self.filepath = filepath
        self.db_path = Path(filepath)
        self.temp_db_path = None
        
    def __enter__(self):
        # Create temp database for faster writes
        self.temp_db_path = Path(tempfile.mktemp(suffix='.mbtiles'))
        self.init_database(self.temp_db_path)
        return self
        
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.temp_db_path and self.temp_db_path.exists():
            if exc_type is None:
                # Move temp to final location
                self.temp_db_path.rename(self.db_path)
            else:
                # Cleanup on error
                self.temp_db_path.unlink()
                
    def init_database(self, db_path: Path):
        conn = sqlite3.connect(str(db_path))
        
        # Optimize SQLite for bulk operations
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA journal_mode = WAL") 
        conn.execute("PRAGMA cache_size = -64000")  # 64MB cache
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA mmap_size = 268435456")  # 256MB memory map
        conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        
        # Create tables
        conn.execute("""
            CREATE TABLE metadata (
                name TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        
        conn.execute("""
            CREATE TABLE tiles (
                zoom_level INTEGER,
                tile_column INTEGER,
                tile_row INTEGER,
                tile_data BLOB,
                PRIMARY KEY (zoom_level, tile_column, tile_row)
            )
        """)
        
        # Create indexes for better performance
        conn.execute("CREATE INDEX IF NOT EXISTS tiles_zoom_idx ON tiles(zoom_level)")
        
        conn.commit()
        conn.close()
        
    def insert_tiles_batch(self, tiles_data: List[Tuple[TileCoordinate, bytes]]):
        if not tiles_data:
            return
            
        conn = sqlite3.connect(str(self.temp_db_path))
        
        # Prepare batch data
        batch = []
        for tile, data in tiles_data:
            # Convert Y coordinate (TMS -> OSM)
            tms_y = (1 << tile.z) - 1 - tile.y
            batch.append((tile.z, tile.x, tms_y, data))
            
        # Bulk insert
        conn.execute("BEGIN TRANSACTION")
        conn.executemany(
            "INSERT OR REPLACE INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
            batch
        )
        conn.execute("COMMIT")
        conn.close()
        
    def set_metadata(self, attribution: Optional[str] = None, name: Optional[str] = None):
        if not attribution and not name:
            return
            
        conn = sqlite3.connect(str(self.temp_db_path))
        
        if attribution:
            if attribution == "osm":
                attribution = DEFAULT_ATTRIBUTION
            conn.execute(
                "INSERT OR REPLACE INTO metadata (name, value) VALUES (?, ?)",
                ("attribution", attribution)
            )
            
        if name:
            conn.execute(
                "INSERT OR REPLACE INTO metadata (name, value) VALUES (?, ?)",
                ("name", name)
            )
            
        conn.commit()
        conn.close()

def deg2num(lat_deg: float, lon_deg: float, zoom: int) -> Tuple[int, int]:
    """Convert lat/lon to tile numbers"""
    lat_rad = math.radians(lat_deg)
    n = 2.0 ** zoom
    x = int((lon_deg + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return x, y

def generate_tile_coordinates(bbox: Tuple[float, float, float, float], 
                            zoom_levels: range) -> List[TileCoordinate]:
    """Generate all tile coordinates for the given bbox and zoom levels"""
    min_lon, min_lat, max_lon, max_lat = bbox
    tiles = []
    
    for z in zoom_levels:
        min_x, max_y = deg2num(min_lat, min_lon, z)
        max_x, min_y = deg2num(max_lat, max_lon, z)
        
        for x in range(min_x, max_x + 1):
            for y in range(min_y, max_y + 1):
                tiles.append(TileCoordinate(x, y, z))
                
    return tiles

async def download_tiles_async(downloader: FastTileDownloader, 
                             tiles: List[TileCoordinate], 
                             progress: ProgressTracker) -> List[Tuple[TileCoordinate, bytes]]:
    """Download tiles concurrently"""
    
    # Create download tasks
    tasks = [downloader.download_tile(tile) for tile in tiles]
    
    # Process results as they complete
    successful_tiles = []
    
    for coro in asyncio.as_completed(tasks):
        tile, data, status = await coro
        
        if status == 'downloaded':
            progress.update(downloaded=1)
            successful_tiles.append((tile, data))
        elif status == 'cached':
            progress.update(cached=1)
            successful_tiles.append((tile, data))
        else:
            progress.update(failed=1)
            
    return successful_tiles

def parse_zoom_levels(ctx, param, value):
    r = re.compile(r"^(\d+)(?:\-(\d+))?$")
    match = r.match(value)
    if match is None:
        raise click.BadParameter("zoom-levels should be a single number or a 3-7 number range")
    low, high = match.groups()
    low = int(low)
    if high is None:
        high = low
    else:
        high = int(high)
    if high < low:
        raise click.BadParameter("zoom-levels should be a low-high range")
    if high > 24:
        raise click.BadParameter("Maximum zoom level is 24")
    return low, high

def parse_bbox(ctx, param, value):
    float_re = r"(\-?(?:\d+)(?:\.\d+)?)"
    r = re.compile(r"^()\s*,\s*()\s*,\s*()\s*,\s*()$".replace("()", float_re))
    match = r.match(value)
    if match is None:
        raise click.BadParameter("bbox should be min-lon,min-lat,max-lon,max-lat")
    min_lon, min_lat, max_lon, max_lat = map(float, match.groups())
    return min_lon, min_lat, max_lon, max_lat

def validate_tiles_url(ctx, param, value):
    if not value:
        return value
    fragments = "{z}", "{x}", "{y}"
    for fragment in fragments:
        if fragment not in value:
            raise click.BadParameter(f"tiles-url should include {', '.join(fragments)}")
    return value

async def lookup_bbox_async(parameter: str, value: str) -> Tuple[Tuple[float, float, float, float], str]:
    """Async version of bbox lookup"""
    url = f"https://nominatim.openstreetmap.org/?{parameter}={urllib.parse.quote_plus(value)}&format=json&limit=1"
    
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            results = await response.json()
            
    boundingbox = results[0]["boundingbox"]
    lat1, lat2, lon1, lon2 = map(float, boundingbox)
    min_lat = min(lat1, lat2)
    max_lat = max(lat1, lat2)
    min_lon = min(lon1, lon2)
    max_lon = max(lon1, lon2)
    return (min_lon, min_lat, max_lon, max_lat), results[0]["display_name"]

@click.command()
@click.argument("mbtiles", type=click.Path(dir_okay=False, file_okay=True), required=False)
@click.option("-z", "--zoom-levels", default="0-3", callback=parse_zoom_levels, help="Zoom levels - defaults to 0-3")
@click.option("-b", "--bbox", default="-180.0,-90.0,180.0,90.0", callback=parse_bbox, help="Bounding box of tiles to retrieve: min-lon,min-lat,max-lon,max-lat")
@click.option("--tiles-url", help="Tile URL server to use. Defaults to OpenStreetMap.", callback=validate_tiles_url)
@click.option("--tiles-subdomains", help="Subdomains to use in the {s} parameter.", default="a,b,c", callback=lambda ctx, param, value: [v.strip() for v in value.split(",")])
@click.option("--country", help="Country to find bounding box for")
@click.option("--city", help="City to find bounding box for")
@click.option("--show-bbox", is_flag=True, help="Show country or city bounding box without downloading tiles")
@click.option("--user-agent", default="github.com/simonw/download-tiles-ultra-fast", help="User-Agent header to send with tile requests")
@click.option("--attribution", help="Attribution to write to the metadata table")
@click.option("--name", help="Name to write to the metadata table")
@click.option("--verbose", is_flag=True, help="Verbose mode - show detailed logs")
@click.option("--cache-dir", help="Folder to cache tiles between runs")
@click.option("--max-concurrent", default=MAX_CONCURRENT_DOWNLOADS, help=f"Maximum concurrent downloads (default: {MAX_CONCURRENT_DOWNLOADS})")
@click.version_option()
def cli(mbtiles, zoom_levels, bbox, tiles_url, tiles_subdomains, country, city, 
        show_bbox, user_agent, attribution, name, verbose, cache_dir, max_concurrent):
    """
    Ultra-fast map tiles downloader with async processing and optimized SQLite operations.
    
    Download map tiles and store them in an MBTiles database with maximum performance.
    Uses concurrent downloads, connection pooling, and optimized database operations.
    """
    asyncio.run(main(mbtiles, zoom_levels, bbox, tiles_url, tiles_subdomains, 
                    country, city, show_bbox, user_agent, attribution, name, 
                    verbose, cache_dir, max_concurrent))

async def main(mbtiles, zoom_levels, bbox, tiles_url, tiles_subdomains, 
               country, city, show_bbox, user_agent, attribution, name, 
               verbose, cache_dir, max_concurrent):
    
    # mbtiles is required unless show_bbox is used
    if not mbtiles and not show_bbox:
        raise click.BadParameter("mbtiles argument is required")
        
    if verbose:
        logging.basicConfig(stream=sys.stderr, level=logging.DEBUG)
    else:
        logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
        
    suggested_name = None
    if country:
        bbox, suggested_name = await lookup_bbox_async("country", country)
    elif city:
        bbox, suggested_name = await lookup_bbox_async("city", city)
        
    if show_bbox:
        click.echo(",".join(map(str, bbox)))
        return
        
    if not attribution and not tiles_url:
        attribution = DEFAULT_ATTRIBUTION
        
    if name is None:
        name = suggested_name
        
    # Generate tile coordinates
    tiles = generate_tile_coordinates(bbox, range(zoom_levels[0], zoom_levels[1] + 1))
    total_tiles = len(tiles)
    
    print(f"Downloading {total_tiles} tiles using {max_concurrent} concurrent connections...")
    
    # Initialize progress tracker
    progress = ProgressTracker(total_tiles)
    
    # Download tiles
    async with FastTileDownloader(
        tiles_url or DEFAULT_TILES_URL,
        tiles_subdomains,
        user_agent,
        cache_dir,
        max_concurrent
    ) as downloader:
        
        # Process tiles in chunks to manage memory
        chunk_size = min(DB_BATCH_SIZE * 10, total_tiles)
        
        with OptimizedMBTilesBuilder(mbtiles) as builder:
            for i in range(0, total_tiles, chunk_size):
                chunk = tiles[i:i + chunk_size]
                successful_tiles = await download_tiles_async(downloader, chunk, progress)
                
                # Insert tiles in batches
                for j in range(0, len(successful_tiles), DB_BATCH_SIZE):
                    batch = successful_tiles[j:j + DB_BATCH_SIZE]
                    builder.insert_tiles_batch(batch)
                    
            # Set metadata
            builder.set_metadata(attribution, name)
            
    # Final progress update
    progress.print_progress()
    print(f"\n\nCompleted! Downloaded {progress.downloaded} tiles, "
          f"used {progress.cached} cached tiles, {progress.failed} failures.")

if __name__ == "__main__":
    cli()
