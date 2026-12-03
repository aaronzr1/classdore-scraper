"""The single term served by this pipeline. Update together for a term rollover."""
import re

TARGET_TERM_CODE = "1080"
TARGET_TERM_YEAR = "2027"
TARGET_TERM_SEASON = "Spring"


def is_target_course(course):
    return (
        re.fullmatch(r"cn\d+tc" + TARGET_TERM_CODE, course.get("id", "")) is not None
        and str(course.get("term_year")) == TARGET_TERM_YEAR
        and course.get("term_season") == TARGET_TERM_SEASON
    )


def validate_courses(courses):
    if not courses or not all(is_target_course(course) for course in courses):
        raise ValueError(
            f"Refusing to publish empty or wrong-term data; expected "
            f"{TARGET_TERM_SEASON} {TARGET_TERM_YEAR} (termCode={TARGET_TERM_CODE})"
        )
