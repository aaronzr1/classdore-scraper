import os, time, argparse, json, zlib, base64, re
import redis
from tqdm import tqdm
from dotenv import load_dotenv
from redis.commands.search.field import TextField, NumericField, TagField
from redis.commands.search.indexDefinition import IndexDefinition, IndexType
from pipeline_config import TARGET_TERM_CODE, is_target_course, validate_courses

BATCH_SIZE = 100
OOM_RETRY_DELAYS = (2, 4, 8, 16, 30, 30)


def write_course_batch(r, courses):
    """Retry only OOM-rejected, idempotent writes after allowing index GC to run."""
    pending = list(courses)
    for attempt in range(len(OOM_RETRY_DELAYS) + 1):
        if not pending:
            return
        pipe = r.pipeline(transaction=False)
        for course in pending:
            pipe.json().set(f"course:{course['id']}", "$", course)
        results = pipe.execute(raise_on_error=False)
        failed = []
        for course, result in zip(pending, results, strict=True):
            if isinstance(result, redis.exceptions.OutOfMemoryError):
                failed.append(course)
            elif isinstance(result, Exception):
                raise result
        if not failed:
            return
        if attempt == len(OOM_RETRY_DELAYS):
            raise redis.exceptions.OutOfMemoryError(
                f"Redis still cannot fit {len(failed)} course updates after bounded retries"
            )
        delay = OOM_RETRY_DELAYS[attempt]
        print(f"Redis memory limit: retrying {len(failed)} rejected writes after {delay}s for index GC", flush=True)
        time.sleep(delay)
        pending = failed


def write_snapshot(r, compressed):
    for attempt in range(len(OOM_RETRY_DELAYS) + 1):
        try:
            r.set("courses:all:compressed", compressed)
            return
        except redis.exceptions.OutOfMemoryError:
            if attempt == len(OOM_RETRY_DELAYS):
                raise
            delay = OOM_RETRY_DELAYS[attempt]
            print(f"Redis memory limit: retrying snapshot after {delay}s for index GC", flush=True)
            time.sleep(delay)

def create_index(r: redis.Redis):
    try:
        schema = [
            TextField("$.id", as_name="id"),
            TagField("$.course_dept_tag", as_name="course_dept_tag"), # for filtering
            TextField("$.course_dept", as_name="course_dept", weight=2),
            TextField("$.course_code", as_name="course_code", weight=2),
            TextField("$.class_section", as_name="class_section"),
            TextField("$.course_title", as_name="course_title", weight=2),
            TagField("$.school_tag", as_name="school_tag"), # for filtering
            TextField("$.school", as_name="school"),
            TextField("$.career", as_name="career"),
            TextField("$.class_type", as_name="class_type"),
            TextField("$.credit_hours", as_name="credit_hours"),
            TextField("$.grading_basis", as_name="grading_basis"),
            TextField("$.consent", as_name="consent"),
            NumericField("$.term_year", as_name="term_year"),
            TextField("$.term_season", as_name="term_season"),
            TextField("$.session", as_name="session"),
            TextField("$.dates", as_name="dates"),
            TextField("$.requirements", as_name="requirements"),
            TextField("$.description", as_name="description"),
            TextField("$.notes", as_name="notes"),
            TextField("$.status", as_name="status"),
            NumericField("$.capacity", as_name="capacity"),
            NumericField("$.enrolled", as_name="enrolled"),
            NumericField("$.wl_capacity", as_name="wl_capacity"),
            NumericField("$.wl_occupied", as_name="wl_occupied"),
            TagField("$.attributes", as_name="attributes"),
            TagField("$.meeting_days", as_name="meeting_days"),
            TagField("$.meeting_times", as_name="meeting_times"),
            TagField("$.meeting_dates", as_name="meeting_dates"),
            TextField("$.instructors[*]", as_name="instructors", no_stem=True),
        ]

        r.ft("idx:courses").create_index(
            fields=schema,
            definition=IndexDefinition(prefix=["course:"], index_type=IndexType.JSON)
        )
        print("Index created.")
    except redis.ResponseError as e:
        if "Index already exists" in str(e):
            print("Index already exists, skipping creation.")
        else:
            raise
def prune_other_terms(r: redis.Redis):
    """Discard only course documents for other terms; keep the current term/index."""
    stale = []
    for key in r.scan_iter(match="course:*", count=BATCH_SIZE):
        name = key.decode() if isinstance(key, bytes) else key
        match = re.fullmatch(r"course:cn\d+tc(\d+)", name)
        if match and match[1] != TARGET_TERM_CODE:
            stale.append(key)
    removed = 0
    for start in range(0, len(stale), BATCH_SIZE):
        removed += r.delete(*stale[start:start + BATCH_SIZE])
    print(f"Removed {removed} course keys outside term {TARGET_TERM_CODE}")


def upload_courses(r: redis.Redis, courses, skip_unchanged=True):
    # Validate before any deletion or write, including when invoked outside CI.
    validate_courses(courses)
    # Merge with existing compressed data to avoid losing data from failed scrapes
    existing_courses = {}
    compressed = r.get("courses:all:compressed")
    if compressed:
        decompressed = zlib.decompress(base64.b64decode(compressed))
        existing_data = json.loads(decompressed.decode())
        existing_courses = {c["id"]: c for c in existing_data if is_target_course(c)}
        print(f"Loaded {len(existing_courses)} existing current-term courses from Redis for merging")

    # Merge: new data overwrites existing entries with same ID
    for course in courses:
        existing_courses[course["id"]] = course

    # Use merged data for upload
    merged_courses = list(existing_courses.values())
    print(f"Uploading {len(merged_courses)} total courses ({len(courses)} from file, {len(merged_courses) - len(courses)} preserved from Redis)")

    # Free obsolete-term storage before adding/updating current-term documents.
    prune_other_terms(r)

    pending_courses = []
    count = 0

    new_courses = 0
    updated_courses = 0
    skipped_courses = 0

    start_time = time.time()
    pbar = tqdm(total=len(merged_courses), desc="Uploading courses", ncols=100, dynamic_ncols=True)

    for course in merged_courses:
        key = f"course:{course['id']}"

        # Only fetch existing data if we need to check for changes
        if skip_unchanged:
            existing = r.json().get(key)
        else:
            # Check if key exists without fetching the data
            existing = r.exists(key)

        if not existing:
            pending_courses.append(course)
            new_courses += 1
        elif skip_unchanged and existing == course:
            skipped_courses += 1
        else:
            # Each JSON write reindexes the document. One complete replacement
            # avoids reindexing once per changed field and accumulating garbage.
            pending_courses.append(course)
            updated_courses += 1

        count += 1
        pbar.update(1)

        if len(pending_courses) >= BATCH_SIZE or count == len(merged_courses):
            batch_start = time.time()
            write_course_batch(r, pending_courses)
            pending_courses = []
            batch_end = time.time()
            elapsed = batch_end - start_time
            batch_time = batch_end - batch_start
            pbar.set_postfix(
                {"Total time": f"{elapsed:.1f}s", "Batch time": f"{batch_time:.1f}s"},
                refresh=True,
            )

    pbar.close()

    compressed = base64.b64encode(zlib.compress(json.dumps(merged_courses).encode()))
    # SET replaces atomically; a rejected write must not erase the serving snapshot.
    write_snapshot(r, compressed)

    total_elapsed = time.time() - start_time
    print(f"\nAll courses uploaded in {total_elapsed:.1f} seconds")
    print(f"Summary: {new_courses} new, {updated_courses} updated, {skipped_courses} unchanged/skipped")
    print(f"Stored {len(merged_courses)} courses into 'courses:all:compressed' (merged from existing data)")

def main():
    parser = argparse.ArgumentParser(description="Upload course data to Redis with optional skip-unchanged")
    parser.add_argument("data_file", help="Path to JSON data file")
    parser.add_argument("--skip-unchanged", action=argparse.BooleanOptionalAction, default=True,
                        help="Skip unchanged courses (enabled by default)")
    args = parser.parse_args()

    # Load environment variables from .env
    load_dotenv()
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379")
    r = redis.Redis.from_url(redis_url)

    # Load course data
    with open(args.data_file, "r", encoding="utf-8") as f:
        courses = json.load(f)

    validate_courses(courses)

    # Ensure numeric fields are ints
    for c in courses:
        for field in ["capacity", "enrolled", "wl_capacity", "wl_occupied", "term_year"]:
            if field in c:
                c[field] = int(c[field]) if c[field] is not None else 0
        
        c["course_dept_tag"] = c.get("course_dept", "")
        c["school_tag"] = c.get("school", "")

    create_index(r)
    upload_courses(r, courses, skip_unchanged=args.skip_unchanged)

if __name__ == "__main__":
    main()
