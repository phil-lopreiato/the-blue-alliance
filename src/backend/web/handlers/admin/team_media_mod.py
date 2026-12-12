import csv
import itertools
import secrets
import string
from collections.abc import Iterable, Iterator
from datetime import datetime
from io import StringIO, TextIOWrapper
from typing import Optional

from flask import abort, redirect, request, Response, url_for
from google.appengine.ext import ndb
from pyre_extensions import none_throws
from werkzeug.wrappers import Response as WerkzeugResponse

from backend.common.helpers.deferred import defer_safe
from backend.common.models.account import Account
from backend.common.models.keys import TeamNumber, Year
from backend.common.models.team import Team
from backend.common.models.team_admin_access import TeamAdminAccess
from backend.web.profiled_render import render_template

CSV_HEADER = ("team_number", "code")
CSV_BATCH_SIZE = 500
CODE_ALPHABET = string.ascii_letters + string.digits
MAX_TEAM_NUMBER = (1 << 63) - 1


def team_media_mod_list(year: Optional[Year] = None, page_num: int = 0) -> str:
    PAGE_SIZE = 1000

    if year is None:
        year = datetime.now().year

    codes_for_year = TeamAdminAccess.query(TeamAdminAccess.year == year)
    highest_code = codes_for_year.order(-TeamAdminAccess.team_number).get(
        projection=[TeamAdminAccess.team_number]
    )
    highest_team_number = highest_code.team_number if highest_code else 0
    last_page = max(0, highest_team_number // PAGE_SIZE)
    if page_num > last_page:
        abort(404)

    start = PAGE_SIZE * page_num
    end = min(start + PAGE_SIZE - 1, MAX_TEAM_NUMBER)
    auth_codes = (
        codes_for_year.filter(
            TeamAdminAccess.team_number >= start,
            TeamAdminAccess.team_number <= end,
        )
        .order(TeamAdminAccess.team_number)
        .fetch()
    )

    page_numbers: Iterable[int] = range(1, last_page + 1)
    if last_page > 20:
        # A very high imported team number can leave thousands of empty buckets.
        nearby = range(max(1, page_num - 10), min(last_page, page_num + 10) + 1)
        page_numbers = sorted({last_page, *nearby})
    page_tabs = [(0, "1-999")]
    for page in page_numbers:
        suffix = "+" if page == last_page else "'s"
        page_tabs.append((page, f"{page * PAGE_SIZE}{suffix}"))

    template_values = {
        "year": year,
        "auth_codes": auth_codes,
        "page_tabs": page_tabs,
        "page_num": page_num,
    }

    return render_template("admin/team_media_mod_list.html", template_values)


def team_media_mod_add():
    return render_template(
        "admin/team_media_mod_add.html",
        {"year": request.args.get("year", datetime.now().year, type=int)},
    )


def team_media_mod_generate() -> str:
    team = Team.query().order(-Team.team_number).get(projection=[Team.team_number])
    return render_template(
        "admin/team_media_mod_generate.html",
        {
            "year": request.args.get("year", datetime.now().year, type=int),
            "highest_team_number": team.team_number if team else None,
        },
    )


def team_media_mod_generate_post() -> Response:
    year = request.form.get("year", type=int)
    if year is None or not datetime.min.year <= year <= datetime.max.year:
        abort(400, description="Enter a valid year.")
    max_team_number = request.form.get("max_team_number", type=int)
    if max_team_number is None or not 1 <= max_team_number <= MAX_TEAM_NUMBER:
        abort(400, description="Enter a valid positive maximum team number.")

    def csv_chunks(last_team: TeamNumber) -> Iterator[str]:
        with StringIO(newline="") as output:
            writer = csv.writer(output)
            writer.writerow(CSV_HEADER)
            for teams in itertools.batched(range(1, last_team + 1), CSV_BATCH_SIZE):
                for team_number in teams:
                    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(15))
                    writer.writerow((team_number, code))
                yield output.getvalue()
                output.seek(0)
                output.truncate()

    return Response(
        csv_chunks(max_team_number),
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="team-mod-codes-{year}.csv"',
            "Cache-Control": "no-store",
        },
    )


# Tasks queued by the previous importer may still call this directly.
def team_media_add_single(year: Year, csv_row: list[str]) -> None:
    team_media_add_group(year, [csv_row])


def team_media_add_group(year: Year, csv_rows: Iterable[list[str]]) -> None:
    expiration = datetime(year, 7, 1)
    codes = {int(row[0]): row[1] for row in csv_rows}
    ndb.put_multi(
        [
            TeamAdminAccess(
                id=TeamAdminAccess.render_key_name(team_number, year),
                team_number=team_number,
                year=year,
                access_code=code,
                expiration=expiration,
            )
            for team_number, code in codes.items()
        ]
    )


def team_media_mod_add_post() -> WerkzeugResponse:
    year = request.form.get("year", type=int)
    if year is None or not datetime.min.year <= year <= datetime.max.year:
        abort(400, description="Enter a valid year.")
    upload = request.files.get("auth_codes_file")
    pasted_csv = request.form.get("auth_codes_csv", "").strip("\ufeff")
    if upload and pasted_csv.strip():
        abort(400, description="Choose a CSV file or paste CSV rows.")
    csv_file = (
        TextIOWrapper(upload.stream, encoding="utf-8-sig", newline="")
        if upload
        else StringIO(pasted_csv, newline="")
    )

    with csv_file:
        # Validate before enqueueing writes, then re-read one batch at a time.
        reader = csv.reader(csv_file, strict=True)
        rows = (row for row in reader if any(value.strip() for value in row))
        has_header = False
        seen_teams: set[TeamNumber] = set()
        try:
            for index, row in enumerate(rows):
                if index == 0 and tuple(value.strip().lower() for value in row) in (
                    CSV_HEADER,
                    ("team_number", "auth_code"),
                ):
                    has_header = True
                    continue
                line = f"CSV line {reader.line_num}"
                if len(row) != 2:
                    abort(400, description=f"{line} must have two columns.")
                team, code = row
                try:
                    team_number = int(team)
                except ValueError:
                    team_number = 0
                if not 1 <= team_number <= MAX_TEAM_NUMBER:
                    abort(400, description=f"{line} has an invalid team number.")
                if not code.strip() or len(code.encode("utf-8")) > 1500:
                    abort(400, description=f"{line} has an invalid code.")
                if team_number in seen_teams:
                    abort(
                        400, description=f"Team {team_number} appears more than once."
                    )
                seen_teams.add(team_number)
        except UnicodeError:
            abort(400, description="The CSV file must use UTF-8 encoding.")
        except csv.Error:
            abort(400, description="The CSV file could not be parsed.")
        if not seen_teams:
            abort(400, description="Provide at least one team and code to import.")

        csv_file.seek(0)
        reader = csv.reader(csv_file, strict=True)
        rows = (row for row in reader if any(value.strip() for value in row))
        if has_header:
            next(rows)
        for batch in itertools.batched(rows, CSV_BATCH_SIZE):
            defer_safe(team_media_add_group, year, batch, _queue="admin")

    return redirect(url_for("admin.team_media_mod_list", year=year))


def team_media_mod_edit(year: Year, team_number: TeamNumber):
    access = TeamAdminAccess.query(
        TeamAdminAccess.year == year, TeamAdminAccess.team_number == team_number
    ).fetch(1)

    if not access:
        abort(404)

    access = access[0]
    account_email = None
    if access.account:
        account = access.account.get()
        account_email = account.email

    template_values = {
        "access": access,
        "account_email": account_email,
    }

    return render_template("admin/team_media_mod_edit.html", template_values)


def team_media_mod_edit_post(year: Year, team_number: TeamNumber):
    access = TeamAdminAccess.query(
        TeamAdminAccess.year == year, TeamAdminAccess.team_number == team_number
    ).fetch()

    if not access:
        abort(404)

    access = access[0]
    access_code = request.form.get("access_code")
    expiration = request.form.get("expiration")
    account_email = request.form.get("account_email")

    account = None
    if account_email:
        accounts = Account.query(Account.email == account_email).fetch(1)
        if accounts:
            account = accounts[0]

    access.access_code = access_code
    access.expiration = datetime.strptime(none_throws(expiration), "%Y-%m-%d")
    access.account = account.key if account else None
    access.put()

    return redirect(
        url_for("admin.team_media_mod_edit", team_number=team_number, year=year)
    )
