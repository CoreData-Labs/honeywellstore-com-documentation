#!/usr/bin/env python3
"""
Download every PDF linked from the Honeywell Store sitemap page.
"""

import logging  # Provides the DEBUG-level console logging
import re  # Provides regular expressions used to sanitize filenames
import sys  # Provides access to stdout and the process exit code
import unicodedata  # Provides Unicode normalization to strip accents from filenames
from dataclasses import (
    dataclass,
)  # Provides a compact way to define the statistics container
from pathlib import Path  # Provides object-oriented file system paths
from typing import (
    Optional,
)  # Provides the Optional type hint for values that may be None
from urllib.parse import unquote, urlparse  # Provides URL decoding and URL parsing

from playwright.sync_api import (  # Import the synchronous Playwright API pieces we need
    APIRequestContext,  # Type of the object used to make HTTP requests with browser cookies
    BrowserContext,  # Type of an isolated browser session
    Error as PlaywrightError,  # Base Playwright exception, renamed for clarity
    Page,  # Type of a single browser tab
    TimeoutError as PlaywrightTimeoutError,  # Playwright timeout exception, renamed for clarity
    sync_playwright,  # Context manager that starts and stops Playwright
)  # End of the Playwright import list

SITEMAP_URL = "https://www.honeywellstore.com/store/sitemap/"  # The page that is scanned for PDF links
DOWNLOAD_DIRECTORY = Path("PDFs")  # Local folder where PDFs are saved
POST_LOAD_WAIT_MILLISECONDS = (
    30_000  # Exactly 30 seconds of waiting after the page loads
)
NAVIGATION_TIMEOUT_MILLISECONDS = (
    120_000  # Maximum time allowed for the page navigation
)
DOWNLOAD_TIMEOUT_MILLISECONDS = 180_000  # Maximum time allowed for each PDF download
PDF_SIGNATURE = (
    b"%PDF-"  # Magic bytes that every valid PDF file contains near its start
)
PDF_SIGNATURE_SEARCH_WINDOW_BYTES = (
    1024  # How many leading bytes are searched for the signature
)
DEFAULT_FILENAME_STEM = "document"  # Fallback name when a sanitized name would be empty

logger = logging.getLogger(
    "honeywell_pdf_downloader"
)  # Named logger used throughout the script


@dataclass  # Auto-generates the constructor and representation for the class below
class DownloadStatistics:  # Holds the counters reported in the final summary
    total_discovered: int = 0  # Number of unique PDF links found on the page
    successfully_downloaded: int = 0  # Number of new PDFs saved to disk
    skipped_as_existing: int = (
        0  # Number of PDFs skipped because a file with the same name already exists
    )
    failed: int = 0  # Number of PDFs that could not be downloaded or saved


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------
def configure_logging() -> None:  # Sets up console logging at the DEBUG level
    logging.basicConfig(  # Configure the root logger
        level=logging.DEBUG,  # Show every message from DEBUG upward
        format="%(asctime)s | %(levelname)-8s | %(funcName)s | %(message)s",  # Timestamp, level, function, message
        stream=sys.stdout,  # Send all log output to the console
    )  # End of the logging configuration


# --------------------------------------------------------------------------
# Filename helpers
# --------------------------------------------------------------------------
def sanitize_filename_stem(
    raw_stem: str,
) -> str:  # Cleans the part of the filename before ".pdf"
    """Return a stem containing only a-z, 0-9 and single inner underscores."""
    decoded_stem = unquote(raw_stem)  # Turn URL escapes like %20 into real characters
    ascii_stem = (  # Convert accented characters to plain ASCII where possible
        unicodedata.normalize("NFKD", decoded_stem)
        .encode("ascii", "ignore")
        .decode("ascii")  # Decompose, drop non-ASCII, decode back
    )  # End of the ASCII conversion
    lowercase_stem = ascii_stem.lower()  # Force all letters to lowercase
    underscored_stem = re.sub(
        r"[^a-z0-9]+", "_", lowercase_stem
    )  # Replace every run of unsupported characters with one underscore
    collapsed_stem = re.sub(r"_+", "_", underscored_stem).strip(
        "_"
    )  # Collapse repeated underscores and trim them from both ends
    return (
        collapsed_stem or DEFAULT_FILENAME_STEM
    )  # Use the fallback name if nothing usable remains


def build_sanitized_filename_from_url(
    pdf_url: str,
) -> str:  # Produces a deterministic safe filename from a PDF URL
    url_path = urlparse(pdf_url).path  # Extract only the path portion of the URL
    original_filename = Path(
        unquote(url_path)
    ).name  # Take the last path segment, URL-decoded
    original_stem = (
        original_filename[: -len(".pdf")]
        if original_filename.lower().endswith(".pdf")
        else original_filename
    )  # Remove the .pdf extension if present
    return f"{sanitize_filename_stem(original_stem)}.pdf"  # Sanitize the stem and re-attach the .pdf extension


def write_bytes_atomically(
    target_path: Path, file_content: bytes
) -> Path:  # Saves data to the exact filename across runs
    """Write bytes to a temporary file and atomically replace target_path."""
    temp_path = target_path.with_name(
        f".{target_path.name}.tmp"
    )  # Temporary file in the same directory
    try:  # Guard the write and atomic replace
        with temp_path.open(
            "wb"
        ) as file_handle:  # Open the temporary file for binary writing
            file_handle.write(file_content)  # Write the PDF bytes
        temp_path.replace(
            target_path
        )  # Atomically move into place at the deterministic filename
        return target_path  # Report the path that was written
    except Exception:  # Clean up the temporary file if anything goes wrong
        temp_path.unlink(missing_ok=True)  # Remove partial temp file if it exists
        raise  # Re-raise the original exception


# --------------------------------------------------------------------------
# Browser steps
# --------------------------------------------------------------------------
def navigate_to_sitemap_and_wait(
    page: Page,
) -> None:  # Opens the sitemap and waits for dynamic content
    logger.info("Navigating to %s", SITEMAP_URL)  # Log the target URL
    page.goto(
        SITEMAP_URL,
        wait_until="domcontentloaded",
        timeout=NAVIGATION_TIMEOUT_MILLISECONDS,
    )  # Load the page and stop waiting at DOM ready
    logger.info(
        "Page loaded. Waiting exactly %d seconds for dynamic content",
        POST_LOAD_WAIT_MILLISECONDS // 1000,
    )  # Log the upcoming wait
    page.wait_for_timeout(
        POST_LOAD_WAIT_MILLISECONDS
    )  # Pause exactly 30 seconds for JavaScript to finish
    logger.info("Wait finished")  # Log that the wait is over


def extract_pdf_links(
    page: Page,
) -> list[str]:  # Finds all unique PDF links on the page
    all_absolute_links: list[str] = (
        page.eval_on_selector_all(  # Run JavaScript in the page to gather link URLs
            "a[href]",
            "elements => elements.map(element => element.href)",  # Select every anchor with an href and return its absolute URL
        )
    )  # End of the JavaScript call
    logger.info(
        "Found %d total link(s) on the page", len(all_absolute_links)
    )  # Log how many links exist in total

    unique_pdf_links: list[str] = []  # Ordered list of PDF links to return
    already_seen_links: set[str] = set()  # Set used to ignore repeated links
    for link in all_absolute_links:  # Examine each link found on the page
        parsed_link = urlparse(link)  # Break the link into scheme, path, and so on
        if parsed_link.scheme not in (
            "http",
            "https",
        ):  # Ignore mailto:, javascript:, and similar links
            continue  # Skip to the next link
        if not parsed_link.path.lower().endswith(
            ".pdf"
        ):  # Keep only links whose path ends in .pdf
            continue  # Skip non-PDF links
        if link in already_seen_links:  # Skip links we have already collected
            continue  # Skip the duplicate
        already_seen_links.add(link)  # Remember that this link has been collected
        unique_pdf_links.append(link)  # Add the link to the result list
        logger.debug("Discovered PDF URL: %s", link)  # Log the discovered PDF URL

    logger.info(
        "Discovered %d unique PDF link(s)", len(unique_pdf_links)
    )  # Log the final PDF link count
    return unique_pdf_links  # Return the list of unique PDF links


def fetch_pdf_bytes(
    request_context: APIRequestContext, pdf_url: str
) -> Optional[bytes]:  # Downloads a URL and returns its bytes or None
    try:  # Guard the network request
        response = request_context.get(
            pdf_url, timeout=DOWNLOAD_TIMEOUT_MILLISECONDS
        )  # Send a GET request that reuses browser cookies
    except (
        PlaywrightError,
        PlaywrightTimeoutError,
    ) as error:  # Handle network errors and timeouts
        logger.error("Request failed for %s: %s", pdf_url, error)  # Log the failure
        return None  # Signal failure to the caller

    if not response.ok:  # A status outside 200-299 means the request failed
        logger.error(
            "HTTP %d %s for %s", response.status, response.status_text, pdf_url
        )  # Log the HTTP error details
        return None  # Signal failure to the caller

    try:  # Guard reading the response body
        response_body = response.body()  # Read the full response content as bytes
    except PlaywrightError as error:  # Handle errors while reading the body
        logger.error(
            "Could not read response body for %s: %s", pdf_url, error
        )  # Log the failure
        return None  # Signal failure to the caller

    logger.debug(  # Log details about the successful response
        "Received %d bytes (content-type: %s) from %s",  # Message template
        len(response_body),  # Number of bytes received
        response.headers.get(
            "content-type", "unknown"
        ),  # Reported content type, or "unknown"
        pdf_url,  # The URL that was downloaded
    )  # End of the log call
    return response_body  # Return the downloaded bytes


def contains_valid_pdf_data(
    response_body: bytes,
) -> bool:  # Checks that the bytes look like a real PDF
    return (
        PDF_SIGNATURE in response_body[:PDF_SIGNATURE_SEARCH_WINDOW_BYTES]
    )  # True if "%PDF-" appears in the first 1024 bytes


# --------------------------------------------------------------------------
# Download orchestration
# --------------------------------------------------------------------------
def process_single_pdf(  # Checks the filename, then downloads, validates, and saves one PDF
    request_context: APIRequestContext,  # Request object used to download the PDF
    pdf_url: str,  # URL of the PDF to process
    download_directory: Path,  # Folder where the PDF will be saved
    statistics: DownloadStatistics,  # Counters that this function updates
) -> None:  # This function returns nothing
    sanitized_filename = build_sanitized_filename_from_url(
        pdf_url
    )  # Create a deterministic filename from the URL
    target_path = (
        download_directory / sanitized_filename
    )  # Always use the exact sanitized filename without _2/_3 suffixes

    if target_path.exists():  # A file with this exact name already exists
        logger.info(
            "Skipping %s: file %s already exists", pdf_url, target_path.name
        )  # Log the skip
        statistics.skipped_as_existing += 1  # Count it as skipped
        return  # Do not download or overwrite anything

    logger.info("Downloading %s", pdf_url)  # Log the start of the download
    response_body = fetch_pdf_bytes(request_context, pdf_url)  # Download the bytes
    if response_body is None:  # The download failed
        statistics.failed += 1  # Count it as a failure
        return  # Stop processing this PDF

    if not contains_valid_pdf_data(response_body):  # The data does not look like a PDF
        logger.error(
            "Response is not valid PDF data, discarding: %s", pdf_url
        )  # Log why it is discarded
        statistics.failed += 1  # Count it as a failure
        return  # Stop processing this PDF

    try:  # Guard the file write
        saved_path = write_bytes_atomically(
            target_path, response_body
        )  # Save the PDF to disk at the exact filename
    except OSError as error:  # Handle disk and permission errors
        logger.error(
            "Could not save %s to %s: %s", pdf_url, target_path, error
        )  # Log the failure
        statistics.failed += 1  # Count it as a failure
        return  # Stop processing this PDF

    statistics.successfully_downloaded += 1  # Count the successful download
    logger.info(
        "Saved %s (%d bytes)", saved_path, len(response_body)
    )  # Log the saved file and its size


def log_final_summary(
    statistics: DownloadStatistics,
) -> None:  # Prints and logs the final statistics
    summary_lines = [  # Lines that make up the summary block
        "=" * 50,  # Top border line
        "FINAL SUMMARY",  # Title line
        "=" * 50,  # Border under the title
        f"Total PDFs discovered:      {statistics.total_discovered}",  # Number of PDFs found
        f"Successfully downloaded:    {statistics.successfully_downloaded}",  # Number of PDFs saved
        f"Skipped (already exist):    {statistics.skipped_as_existing}",  # Number of PDFs skipped
        f"Failed:                     {statistics.failed}",  # Number of PDFs that failed
        "=" * 50,  # Bottom border line
    ]  # End of the summary lines
    for summary_line in summary_lines:  # Output each line of the summary
        logger.info(summary_line)  # Write the line to the log
        print(summary_line)  # Also print it plainly to the console


def run() -> int:  # Main workflow; returns the process exit code
    configure_logging()  # Turn on DEBUG logging first
    statistics = DownloadStatistics()  # Create the counters for this run

    DOWNLOAD_DIRECTORY.mkdir(
        parents=True, exist_ok=True
    )  # Create the PDFs/ folder if it is missing
    logger.info(
        "Download directory ready: %s", DOWNLOAD_DIRECTORY.resolve()
    )  # Log the folder's full path

    try:  # Outer guard so the summary is always printed
        with sync_playwright() as playwright_instance:  # Start Playwright and stop it automatically afterwards
            browser = playwright_instance.chromium.launch(
                headless=False
            )  # Don't Launch a headless Chromium browser
            browser_context: BrowserContext = browser.new_context(
                accept_downloads=True
            )  # Create an isolated browser session
            page = browser_context.new_page()  # Open a new tab
            try:  # Make sure the browser is always closed
                try:  # Guard the navigation step
                    navigate_to_sitemap_and_wait(
                        page
                    )  # Load the sitemap and wait 30 seconds
                except (
                    PlaywrightError,
                    PlaywrightTimeoutError,
                ) as error:  # Handle navigation errors and timeouts
                    logger.exception(
                        "Navigation failed: %s", error
                    )  # Log the error with its traceback
                    return 1  # Exit with a failure code

                try:  # Guard the extraction step
                    pdf_links = extract_pdf_links(
                        page
                    )  # Collect the PDF links from the page
                except (
                    PlaywrightError
                ) as error:  # Handle errors raised while reading the page
                    logger.exception(
                        "Link extraction failed: %s", error
                    )  # Log the error with its traceback
                    return 1  # Exit with a failure code

                statistics.total_discovered = len(
                    pdf_links
                )  # Record how many PDFs were discovered

                for position, pdf_url in enumerate(
                    pdf_links, start=1
                ):  # Process each PDF, counting from 1
                    logger.info(
                        "Processing %d of %d", position, len(pdf_links)
                    )  # Log the progress
                    try:  # Guard each individual PDF
                        process_single_pdf(  # Download and save this PDF
                            browser_context.request,
                            pdf_url,
                            DOWNLOAD_DIRECTORY,
                            statistics,  # Pass the request object, URL, folder, and counters
                        )  # End of the call
                    except (
                        Exception
                    ) as error:  # Catch anything unexpected so one PDF cannot stop the run
                        logger.exception(
                            "Unexpected error while processing %s: %s", pdf_url, error
                        )  # Log the error with its traceback
                        statistics.failed += 1  # Count it as a failure
            finally:  # Always runs, even after errors or early returns
                browser_context.close()  # Close the browser session
                browser.close()  # Close the browser itself
    except (
        PlaywrightError
    ) as error:  # Handle failures such as a missing browser installation
        logger.exception(
            "Could not start the browser (did you run 'playwright install chromium'?): %s",
            error,
        )  # Log a helpful hint
        return 1  # Exit with a failure code
    finally:  # Always runs, so the summary is never skipped
        log_final_summary(statistics)  # Print the final statistics

    return (
        0 if statistics.failed == 0 else 2
    )  # Exit code 0 if all went well, otherwise 2


if __name__ == "__main__":  # Only run when executed directly, not when imported
    sys.exit(run())  # Run the workflow and pass its result as the exit code
