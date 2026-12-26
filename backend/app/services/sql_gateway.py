"""SQL-schema-aware gateway, sandbox runner, and direct DB writer for BONC profile extraction.

This module implements the schema-driven parallel gateway without touching the core extraction
model:
1. Built-in BONC preset (``bonc_mssql``) matching the ``RN_BoncNetwork_Prod`` tables in
   ``res/database/Results.part2.csv`` (``BoncUser``, ``UserAddresses``, ``UserSocialLinks``,
   ``UserEducations``, ``UserExperiences``, ``CareerPreferences``).
2. Parsers for custom SQL DDL (``CREATE TABLE ...``) and SQL Server ``sys.columns`` CSV exports so
   any admin/integrator can upload a target database schema and auto-map fields to it.
3. Deterministic mapper + parameterized SQL preview generator.
4. Sandbox SQLite runner (isolated local test DB) and direct MSSQL/SQLite writer (``pymssql`` /
   ``sqlite3``) for production persistence in a single transaction.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, Field

from app.config import Settings
from app.errors import LegalBotError
from app.services.profile_fields import CUSTOM_PREFIX, FieldDef, ProfileFieldConfig, ProfileFieldConfigUpdate, ProfileFieldStore

logger = logging.getLogger(__name__)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_NORM_RE = re.compile(r"[^a-z0-9]")
# FreeTDS/DB-Lib errors (pymssql) for a connection lost after it opened: 20003 timed out,
# 20004 read failed, 20006 write failed, 20017 unexpected EOF, 20047 DBPROCESS is dead.
_MSSQL_CONNECTION_LOST_CODES = frozenset({20003, 20004, 20006, 20017, 20047})
_MSSQL_CONNECTION_LOST_TEXT = (
    "server connection timed out", "dbprocess is dead", "read from the server failed",
    "write to the server failed", "unexpected eof from the server",
)

Dialect = Literal["mssql", "sqlite", "postgres", "mysql"]
TableMode = Literal["upsert_user", "replace_children", "insert_rows"]
ReplaceStrategy = Literal["soft_delete", "delete"]


def _close_quietly(conn: Any) -> None:
    """Close a DB connection; one the server already dropped may fail to close, which changes nothing."""
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class SqlGatewayError(LegalBotError):
    """Domain error for SQL schema gateway / persistence failures."""

    def __init__(
        self,
        message: str,
        code: str = "SQL_GATEWAY_ERROR",
        status_code: int = 400,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.code = code
        self.status_code = status_code


# ---------------------------------------------------------------------------
# Schema Models
# ---------------------------------------------------------------------------
class SqlColumnSpec(BaseModel):
    name: str
    data_type: str = "nvarchar"
    max_chars: int | None = None
    nullable: bool = True
    is_identity: bool = False
    is_primary_key: bool = False
    fk_table: str | None = None
    source: str | None = None  # canonical path, custom.<id>, or $user_id / $uuid / $now / $index
    default_value: Any = None
    # Profile value -> the value the column accepts (e.g. a CHECK constraint's list). With a map,
    # any value outside it falls back to default_value rather than failing the whole save.
    value_map: dict[str, Any] | None = None
    # A new resume without this value sets the column to NULL instead of keeping the old value
    # (fields that come from the resume, like total experience). Off: an empty value never wipes.
    clear_when_empty: bool = False


class SqlTableSpec(BaseModel):
    schema_name: str = "dbo"
    table_name: str
    mode: TableMode = "upsert_user"
    primary_key: str = "Id"
    user_fk_column: str | None = None
    collection_source: str | None = None
    soft_delete_column: str | None = None
    replace_strategy: ReplaceStrategy = "delete"
    # replace_children: a new resume with none of these (no languages, say) still removes the old
    # rows. Off: the old rows stay when the resume has none.
    clear_when_empty: bool = False
    columns: list[SqlColumnSpec] = Field(default_factory=list)


class SqlSchemaSpec(BaseModel):
    id: str
    name: str
    dialect: Dialect = "mssql"
    description: str = ""
    source_format: Literal["preset", "ddl", "csv", "json"] = "json"
    tables: list[SqlTableSpec] = Field(default_factory=list)
    unmapped_profile_fields: list[str] = Field(default_factory=list)
    unmapped_columns: list[str] = Field(default_factory=list)
    updated_at: str | None = None
    updated_by: str | None = None


class SqlSchemaImportRequest(BaseModel):
    id: str | None = None
    name: str = Field(min_length=1, max_length=120)
    dialect: Dialect = "mssql"
    format: Literal["ddl", "csv", "json"] = "ddl"
    content: str = Field(min_length=1, max_length=500_000)
    sync_custom_fields: bool = False


class SqlSchemaStoreData(BaseModel):
    active_schema_id: str = "bonc_mssql"
    schemas: list[SqlSchemaSpec] = Field(default_factory=list)


class SqlStatementPreview(BaseModel):
    table: str
    operation: str
    sql: str
    params: list[Any] = Field(default_factory=list)


class TableWriteSummary(BaseModel):
    table: str
    operation: str
    rows_affected: int = 0
    rows: list[dict[str, Any]] = Field(default_factory=list)


class SqlExecutionResult(BaseModel):
    schema_id: str
    schema_name: str
    dialect: str
    target: Literal["sandbox_sqlite", "database", "preview_only"]
    saved: bool = False
    user_id: str | None = None
    tables: list[TableWriteSummary] = Field(default_factory=list)
    statements: list[SqlStatementPreview] = Field(default_factory=list)
    unmapped_profile_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    queried_back: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Built-in BONC SQL Server Preset (Prod Results.part2.csv + Staging Results.part5.csv)
# ---------------------------------------------------------------------------
BONC_UNMAPPED_PROFILE_FIELDS: tuple[str, ...] = (
    "education_and_experience.experience[].key_outcomes (aggregated into CandidateProfiles.KeyOutcomes)",
    "career_preferences.preferred_country (no Country column in CareerPreferences)",
    "profile_image (BoncUser.ProfilePicture expects a stored file URL/path, not raw base64)",
)


def _col(
    name: str,
    data_type: str = "nvarchar",
    *,
    max_chars: int | None = None,
    nullable: bool = True,
    pk: bool = False,
    fk: str | None = None,
    source: str | None = None,
    default: Any = None,
    value_map: dict[str, Any] | None = None,
    clear: bool = False,
) -> SqlColumnSpec:
    return SqlColumnSpec(
        name=name,
        data_type=data_type,
        max_chars=max_chars,
        nullable=nullable,
        is_primary_key=pk,
        fk_table=fk,
        source=source,
        default_value=default,
        value_map=value_map,
        clear_when_empty=clear,
    )


# CK_CandidateLanguages_Proficiency allows only Native, Expert, Professional, Intermediate and
# Beginner (checked on RN_BoncNetwork_Staging, 2026-12-07); the profile uses the levels below.
LANGUAGE_PROFICIENCY_TO_DB = {
    "Elementary": "Beginner",
    "Conversational": "Intermediate",
    "Professional": "Professional",
    "Fluent": "Expert",
    "Native / Bilingual": "Native",
}


def build_bonc_mssql_preset() -> SqlSchemaSpec:
    """Target schema derived from RN_BoncNetwork_Prod (Results.part2.csv) and RN_BoncNetwork_Staging (Results.part5.csv)."""
    return SqlSchemaSpec(
        id="bonc_mssql",
        name="BONC Network Staging & Prod (MSSQL)",
        dialect="mssql",
        description=(
            "Pre-loaded from BONC's SQL Server schema (BoncUser, UserAddresses, UserSocialLinks, "
            "UserEducations, UserExperiences, CareerPreferences, CandidateProfiles, CandidateSkills, "
            "CandidateCertifications, CandidateLanguages)."
        ),
        source_format="preset",
        tables=[
            SqlTableSpec(
                schema_name="dbo",
                table_name="BoncUser",
                mode="upsert_user",
                primary_key="UserRowId",
                user_fk_column="UserRowId",
                columns=[
                    _col("UserRowId", "uniqueidentifier", nullable=False, pk=True, source="$user_id"),
                    _col("FirstName", "nvarchar", max_chars=100, source="basic_details.first_name"),
                    _col("MiddleName", "nvarchar", max_chars=100, source="basic_details.middle_name"),
                    _col("LastName", "nvarchar", max_chars=100, source="basic_details.last_name"),
                    _col("AlternatePhoneNumber", "nvarchar", max_chars=20, source="basic_details.alternate_phone_number"),
                    _col("Gender", "nvarchar", max_chars=100, source="basic_details.gender"),
                    _col("Profession", "nvarchar", max_chars=150, source="networking.profession"),
                    _col("Location", "nvarchar", max_chars=150, source="networking.location"),
                    _col("DateOfBirth", "datetime2", source="networking.date_of_birth"),
                    _col("TagLine", "nvarchar", max_chars=300, source="networking.tag_line"),
                    _col("ProfileDescription", "nvarchar", source="networking.about"),
                    _col("UpdatedOn", "datetime", source="$now"),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="UserAddresses",
                mode="replace_children",
                primary_key="AddressId",
                user_fk_column="UserId",
                collection_source="basic_details._addresses",
                soft_delete_column="IsDeleted",
                replace_strategy="soft_delete",
                columns=[
                    _col("AddressId", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="BoncUser", source="$user_id"),
                    _col("BusinessId", "int", nullable=False, default=0),
                    _col("AddressLabel", "nvarchar", max_chars=50, source="label"),
                    _col("Address1", "nvarchar", max_chars=255, nullable=False, source="line1", default=""),
                    _col("Address2", "nvarchar", max_chars=255, source="line2"),
                    _col("LandMark", "nvarchar", max_chars=200, source="landmark"),
                    _col("City", "nvarchar", max_chars=100, nullable=False, source="city", default=""),
                    _col("State", "nvarchar", max_chars=100, nullable=False, source="state", default=""),
                    _col("Country", "nvarchar", max_chars=100, nullable=False, source="country", default=""),
                    _col("Pincode", "nvarchar", max_chars=20, nullable=False, source="pincode", default=""),
                    _col("IsDefault", "bit", nullable=False, source="is_default", default=False),
                    _col("IsDeleted", "bit", nullable=False, default=False),
                    _col("EntityType", "nvarchar", max_chars=100, nullable=False, default="User"),
                    _col("CreatedOn", "datetime", nullable=False, source="$now"),
                    _col("UpdatedOn", "datetime", source="$now"),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="UserSocialLinks",
                mode="replace_children",
                clear_when_empty=True,  # a new resume replaces this section fully
                primary_key="Id",
                user_fk_column="UserId",
                collection_source="networking.social_links",
                replace_strategy="delete",
                columns=[
                    _col("Id", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="BoncUser", source="$user_id"),
                    _col("Platform", "nvarchar", max_chars=50, nullable=False, source="platform", default="Other"),
                    _col("Url", "nvarchar", max_chars=500, nullable=False, source="url"),
                    _col("SortOrder", "int", nullable=False, source="$index", default=0),
                    _col("IsActive", "bit", nullable=False, default=True),
                    _col("CreatedAt", "datetime2", nullable=False, source="$now"),
                    _col("UpdatedAt", "datetime2", source="$now"),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="UserEducations",
                mode="replace_children",
                clear_when_empty=True,  # a new resume replaces this section fully
                primary_key="Id",
                user_fk_column="UserId",
                collection_source="education_and_experience.education",
                soft_delete_column="IsDeleted",
                replace_strategy="soft_delete",
                columns=[
                    _col("Id", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="BoncUser", source="$user_id"),
                    _col("InstituteName", "nvarchar", max_chars=200, nullable=False, source="institute_name", default=""),
                    _col("Degree", "nvarchar", max_chars=100, nullable=False, source="degree", default=""),
                    _col("FieldOfStudy", "nvarchar", max_chars=150, source="field_of_study"),
                    _col("Location", "nvarchar", max_chars=150, source="location"),
                    _col("FromDate", "datetime2", source="from_date"),
                    _col("ToDate", "datetime2", source="to_date"),
                    _col("IsCurrent", "bit", nullable=False, source="currently_studying_here", default=False),
                    _col("Description", "nvarchar", source="description"),
                    _col("SortOrder", "int", nullable=False, source="$index", default=0),
                    _col("IsDeleted", "bit", nullable=False, default=False),
                    _col("CreatedAt", "datetime2", nullable=False, source="$now"),
                    _col("UpdatedAt", "datetime2", source="$now"),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="UserExperiences",
                mode="replace_children",
                clear_when_empty=True,  # a new resume replaces this section fully
                primary_key="Id",
                user_fk_column="UserId",
                collection_source="education_and_experience.experience",
                soft_delete_column="IsDeleted",
                replace_strategy="soft_delete",
                columns=[
                    _col("Id", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="BoncUser", source="$user_id"),
                    _col("CompanyName", "nvarchar", max_chars=200, nullable=False, source="company_name", default=""),
                    _col("Designation", "nvarchar", max_chars=150, nullable=False, source="designation", default=""),
                    _col("Description", "nvarchar", source="description"),
                    _col("Location", "nvarchar", max_chars=150, source="location"),
                    _col("EmploymentType", "nvarchar", max_chars=50, source="employment_type"),
                    _col("FromDate", "datetime2", source="from_date"),
                    _col("ToDate", "datetime2", source="to_date"),
                    _col("IsCurrentlyWorking", "bit", nullable=False, source="currently_working_here", default=False),
                    _col("SortOrder", "int", nullable=False, source="$index", default=0),
                    _col("IsDeleted", "bit", nullable=False, default=False),
                    _col("CreatedAt", "datetime2", nullable=False, source="$now"),
                    _col("UpdatedAt", "datetime2", source="$now"),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="CareerPreferences",
                mode="upsert_user",
                primary_key="PreferenceId",
                user_fk_column="UserId",
                columns=[
                    _col("PreferenceId", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="BoncUser", source="$user_id"),
                    _col("LookingFor", "nvarchar", max_chars=20, nullable=False, source="career_preferences.mode", default="Looking for Job"),
                    _col("JobCategory", "nvarchar", max_chars=100, source="career_preferences.job_category"),
                    _col("ExperienceMin", "int", source="career_preferences.experience_years_min"),
                    _col("ExperienceMax", "int", source="career_preferences.experience_years_max"),
                    _col("SalaryMin", "decimal", source="career_preferences.salary_inr_per_year_min"),
                    _col("SalaryMax", "decimal", source="career_preferences.salary_inr_per_year_max"),
                    _col("WorkMode", "nvarchar", max_chars=50, source="career_preferences.work_mode"),
                    _col("City", "nvarchar", max_chars=100, source="career_preferences.preferred_city"),
                    _col("State", "nvarchar", max_chars=100, source="career_preferences.preferred_state"),
                    _col("EmploymentType", "nvarchar", max_chars=50, source="career_preferences.employment_type"),
                    _col("IsActive", "bit", nullable=False, default=True),
                    _col("CreatedOn", "datetime2", nullable=False, source="$now"),
                    _col("UpdatedOn", "datetime2", source="$now"),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="CandidateProfiles",
                mode="upsert_user",
                primary_key="UserId",
                user_fk_column="UserId",
                columns=[
                    _col("UserId", "uniqueidentifier", nullable=False, pk=True, fk="BoncUser", source="$user_id"),
                    _col("Headline", "nvarchar", max_chars=200, source="networking.tag_line"),
                    _col("Summary", "nvarchar", max_chars=4000, source="networking.about"),
                    _col("IsFresher", "bit", nullable=False, source="job_profile.is_fresher", default=False),
                    _col("TotalExperience", "decimal", source="job_profile.total_experience_years", clear=True),
                    _col("CurrentCompany", "nvarchar", max_chars=200, source="job_profile.current_company", clear=True),
                    _col("CurrentDesignation", "nvarchar", max_chars=200, source="job_profile.current_designation", clear=True),
                    _col("CurrentSalary", "decimal", source="job_profile.current_salary_amount"),
                    _col("CurrentSalaryPeriod", "nvarchar", max_chars=20, source="job_profile.current_salary_unit"),
                    _col("ExpectedSalary", "decimal", source="job_profile.expected_salary_amount"),
                    _col("ExpectedSalaryPeriod", "nvarchar", max_chars=20, source="job_profile.expected_salary_unit"),
                    _col("IsImmediateJoinee", "bit", nullable=False, source="job_profile.join_immediately", default=False),
                    _col("IsServingNoticePeriod", "bit", nullable=False, source="job_profile.serving_notice_period", default=False),
                    _col("NoticePeriodValue", "int", source="job_profile.notice_period_value"),
                    _col("NoticePeriodUnit", "nvarchar", max_chars=20, source="job_profile.notice_period_unit"),
                    _col("CurrentCity", "nvarchar", max_chars=100, source="job_profile.city"),
                    _col("CurrentState", "nvarchar", max_chars=100, source="job_profile.state"),
                    _col("LinkedInProfileUrl", "nvarchar", max_chars=500, source="job_profile.linkedin_url", clear=True),
                    _col("Tools", "nvarchar", max_chars=1500, source="job_profile.tools", clear=True),
                    _col("IndustryClusters", "nvarchar", max_chars=300, source="job_profile.industry_clusters", clear=True),
                    _col("SubDomains", "nvarchar", max_chars=1000, source="job_profile.sub_domains", clear=True),
                    _col("TargetRoles", "nvarchar", max_chars=1000, source="job_profile.target_roles"),
                    _col("WorkModes", "nvarchar", max_chars=50, source="job_profile.work_modes"),
                    _col("PreferredLocations", "nvarchar", max_chars=1000, source="job_profile.preferred_locations"),
                    _col("IsOpenToRelocation", "bit", nullable=False, source="job_profile.open_to_relocation", default=False),
                    _col("KeyOutcomes", "nvarchar", max_chars=600, source="job_profile.key_outcomes", clear=True),
                    _col("IsOpenToWork", "bit", nullable=False, source="job_profile.open_to_work", default=False),
                    _col("ShowOnProfile", "bit", nullable=False, source="job_profile.show_job_profile_on_public_profile", default=False),
                    _col("ShowResumeOnProfile", "bit", nullable=False, source="job_profile.let_signed_in_members_open_resume", default=False),
                    _col("ShareResumeWithRecruiters", "bit", nullable=False, source="job_profile.share_resume_with_verified_businesses", default=False),
                    _col("ResumeFileName", "nvarchar", max_chars=260, source="job_profile.resume_file_name"),
                    _col("CreatedAt", "datetime2", nullable=False, source="$now"),
                    _col("UpdatedAt", "datetime2", source="$now"),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="CandidateSkills",
                mode="replace_children",
                clear_when_empty=True,  # a new resume replaces this section fully
                primary_key="Id",
                user_fk_column="UserId",
                collection_source="education_and_experience._skills_flat",
                replace_strategy="delete",
                columns=[
                    _col("Id", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="CandidateProfiles", source="$user_id"),
                    _col("Kind", "nvarchar", max_chars=20, nullable=False, source="tier", default="Primary"),
                    _col("Name", "nvarchar", max_chars=100, nullable=False, source="name"),
                    _col("Proficiency", "int", nullable=False, source="proficiency", default=5),
                    _col("Years", "decimal", source="years"),
                    _col("SortOrder", "int", nullable=False, source="$index", default=0),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="CandidateCertifications",
                mode="replace_children",
                clear_when_empty=True,  # a new resume replaces this section fully
                primary_key="Id",
                user_fk_column="UserId",
                collection_source="education_and_experience.certifications",
                replace_strategy="delete",
                columns=[
                    _col("Id", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="CandidateProfiles", source="$user_id"),
                    _col("Name", "nvarchar", max_chars=200, nullable=False, source="name"),
                    _col("IssuedBy", "nvarchar", max_chars=200, nullable=False, source="issuer", default=""),
                    _col("CredentialUrl", "nvarchar", max_chars=500, source="credential_url"),
                    _col("IssueDate", "datetime2", source="issue_date"),
                    _col("ValidTill", "datetime2", source="expiry_date"),
                    _col("SortOrder", "int", nullable=False, source="$index", default=0),
                ],
            ),
            SqlTableSpec(
                schema_name="dbo",
                table_name="CandidateLanguages",
                mode="replace_children",
                clear_when_empty=True,  # a new resume replaces this section fully
                primary_key="Id",
                user_fk_column="UserId",
                collection_source="education_and_experience.languages",
                replace_strategy="delete",
                columns=[
                    _col("Id", "uniqueidentifier", nullable=False, pk=True, source="$uuid"),
                    _col("UserId", "uniqueidentifier", nullable=False, fk="CandidateProfiles", source="$user_id"),
                    _col("Language", "nvarchar", max_chars=50, nullable=False, source="language"),
                    _col("Proficiency", "nvarchar", max_chars=20, nullable=False, source="proficiency",
                         default="Professional", value_map=LANGUAGE_PROFICIENCY_TO_DB),
                    _col("SortOrder", "int", nullable=False, source="$index", default=0),
                ],
            ),
        ],
        unmapped_profile_fields=list(BONC_UNMAPPED_PROFILE_FIELDS),
    )


# ---------------------------------------------------------------------------
# Auto-mapping heuristics for uploaded DDL / CSV schemas
# ---------------------------------------------------------------------------
_USER_COLUMN_ALIASES: dict[str, str] = {
    "firstname": "basic_details.first_name",
    "fname": "basic_details.first_name",
    "middlename": "basic_details.middle_name",
    "lastname": "basic_details.last_name",
    "lname": "basic_details.last_name",
    "fullname": "basic_details.first_name",
    "alternatephonenumber": "basic_details.alternate_phone_number",
    "altphone": "basic_details.alternate_phone_number",
    "secondaryphone": "basic_details.alternate_phone_number",
    "gender": "basic_details.gender",
    "profession": "networking.profession",
    "headline": "networking.tag_line",
    "tagline": "networking.tag_line",
    "bio": "networking.about",
    "about": "networking.about",
    "summary": "networking.about",
    "profiledescription": "networking.about",
    "location": "networking.location",
    "dateofbirth": "networking.date_of_birth",
    "dob": "networking.date_of_birth",
    "lookingfor": "career_preferences.mode",
    "careermode": "career_preferences.mode",
    "jobcategory": "career_preferences.job_category",
    "experiencemin": "career_preferences.experience_years_min",
    "experiencemax": "career_preferences.experience_years_max",
    "salarymin": "career_preferences.salary_inr_per_year_min",
    "salarymax": "career_preferences.salary_inr_per_year_max",
    "workmode": "career_preferences.work_mode",
    "preferredcity": "career_preferences.preferred_city",
    "preferredstate": "career_preferences.preferred_state",
    "preferredcountry": "career_preferences.preferred_country",
    "employmenttype": "career_preferences.employment_type",
    "totalexperience": "job_profile.total_experience_years",
    "totalexperienceyears": "job_profile.total_experience_years",
    "currentcompany": "job_profile.current_company",
    "currentdesignation": "job_profile.current_designation",
    "currentsalary": "job_profile.current_salary_amount",
    "expectedsalary": "job_profile.expected_salary_amount",
    "noticeperiod": "job_profile.notice_period_value",
    "noticeperiodvalue": "job_profile.notice_period_value",
    "noticeperiodunit": "job_profile.notice_period_unit",
    "isfresher": "job_profile.is_fresher",
    "opentorelocation": "job_profile.open_to_relocation",
    "opentowork": "job_profile.open_to_work",
    "linkedinurl": "job_profile.linkedin_url",
    "linkedinprofileurl": "job_profile.linkedin_url",
    "resumefilename": "job_profile.resume_file_name",
    "city": "basic_details.primary_address.city",
    "state": "basic_details.primary_address.state",
    "country": "basic_details.primary_address.country",
    "pincode": "basic_details.primary_address.pincode",
    "zipcode": "basic_details.primary_address.pincode",
    "postalcode": "basic_details.primary_address.pincode",
    "landmark": "basic_details.primary_address.landmark",
    "address1": "basic_details.primary_address.house_flat_building",
    "address2": "basic_details.primary_address.street_area_locality",
}

_CHILD_TABLE_RULES: tuple[tuple[tuple[str, ...], str, dict[str, str]], ...] = (
    (
        ("experi", "employment", "workhistory"),
        "education_and_experience.experience",
        {
            "company": "company_name", "companyname": "company_name", "employer": "company_name", "organization": "company_name",
            "designation": "designation", "title": "designation", "role": "designation", "jobtitle": "designation",
            "employmenttype": "employment_type", "location": "location",
            "fromdate": "from_date", "startdate": "from_date", "todate": "to_date", "enddate": "to_date",
            "iscurrentlyworking": "currently_working_here", "iscurrent": "currently_working_here", "currentlyworkinghere": "currently_working_here",
            "description": "description", "keyoutcomes": "key_outcomes", "achievements": "key_outcomes",
        },
    ),
    (
        ("educat", "academ", "degree"),
        "education_and_experience.education",
        {
            "institutename": "institute_name", "institution": "institute_name", "school": "institute_name", "university": "institute_name", "college": "institute_name",
            "degree": "degree", "qualification": "degree",
            "fieldofstudy": "field_of_study", "major": "field_of_study", "specialization": "field_of_study",
            "location": "location",
            "fromdate": "from_date", "startdate": "from_date", "todate": "to_date", "enddate": "to_date",
            "iscurrent": "currently_studying_here", "currentlystudyinghere": "currently_studying_here",
            "description": "description",
        },
    ),
    (
        ("social", "links"),
        "networking.social_links",
        {"platform": "platform", "network": "platform", "url": "url", "link": "url"},
    ),
    (
        ("address",),
        "basic_details._addresses",
        {
            "addresslabel": "label", "label": "label",
            "address1": "line1", "line1": "line1", "houseflatbuilding": "line1",
            "address2": "line2", "line2": "line2", "streetarealocality": "line2",
            "landmark": "landmark", "city": "city", "state": "state", "country": "country",
            "pincode": "pincode", "zipcode": "pincode", "isdefault": "is_default",
        },
    ),
    (
        ("skill",),
        "education_and_experience._skills_flat",
        {"skillname": "name", "name": "name", "skill": "name", "proficiency": "proficiency", "rating": "proficiency", "years": "years", "tier": "tier"},
    ),
    (
        ("lang",),
        "education_and_experience.languages",
        {"language": "language", "languagename": "language", "name": "language", "proficiency": "proficiency", "level": "proficiency"},
    ),
    (
        ("cert",),
        "education_and_experience.certifications",
        {
            "name": "name", "certificationname": "name", "title": "name",
            "issuer": "issuer", "issuingorganization": "issuer", "authority": "issuer",
            "issuedate": "issue_date", "expirydate": "expiry_date", "doesnotexpire": "does_not_expire",
            "credentialurl": "credential_url", "url": "credential_url",
        },
    ),
)

_SYSTEM_COL_DEFAULTS: dict[str, tuple[str | None, Any]] = {
    "sortorder": ("$index", 0),
    "displayorder": ("$index", 0),
    "isdeleted": (None, False),
    "isactive": (None, True),
    "createdat": ("$now", None),
    "createdon": ("$now", None),
    "updatedat": ("$now", None),
    "updatedon": ("$now", None),
}


def _norm(name: str) -> str:
    return _NORM_RE.sub("", name.lower())


def _auto_map_table(table: SqlTableSpec, custom_ids: set[str] | None = None) -> list[str]:
    """Populate missing ``source``/``mode``/``collection_source`` on a parsed table and return unmapped column labels."""
    t_norm = _norm(table.table_name)
    matched_rule = next(
        ((tokens, coll, aliases) for tokens, coll, aliases in _CHILD_TABLE_RULES if any(tok in t_norm for tok in tokens)),
        None,
    )
    if matched_rule and table.collection_source is None:
        _, coll, _ = matched_rule
        table.mode = "replace_children"
        table.collection_source = coll
    child_aliases = matched_rule[2] if matched_rule else {}
    unmapped: list[str] = []

    for col in table.columns:
        if col.is_identity:
            continue
        c_norm = _norm(col.name)
        if col.source:
            continue
        if col.is_primary_key and table.mode == "replace_children":
            col.source = "$uuid" if "guid" in col.data_type.lower() or "unique" in col.data_type.lower() or "char" in col.data_type.lower() else None
            continue
        if c_norm in {"userid", "userrowid", "candidateid", "profileid"}:
            col.source = "$user_id"
            if table.user_fk_column is None:
                table.user_fk_column = col.name
            continue
        if col.is_primary_key and table.mode == "upsert_user":
            if c_norm in {"userid", "userrowid"}:
                col.source = "$user_id"
                table.user_fk_column = col.name
            else:
                col.source = "$uuid" if "unique" in col.data_type.lower() or "char" in col.data_type.lower() else None
            continue
        if c_norm in _SYSTEM_COL_DEFAULTS:
            src, dflt = _SYSTEM_COL_DEFAULTS[c_norm]
            col.source = src
            if col.default_value is None and dflt is not None:
                col.default_value = dflt
            if c_norm == "isdeleted" and table.soft_delete_column is None:
                table.soft_delete_column = col.name
                table.replace_strategy = "soft_delete"
            continue
        if table.collection_source and c_norm in child_aliases:
            col.source = child_aliases[c_norm]
            continue
        if not table.collection_source and c_norm in _USER_COLUMN_ALIASES:
            col.source = _USER_COLUMN_ALIASES[c_norm]
            continue
        snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", col.name).lower()
        if custom_ids and snake in custom_ids:
            col.source = CUSTOM_PREFIX + snake
            continue
        if not col.nullable and col.default_value is None:
            col.default_value = _fallback_default_for_type(col.data_type)
        unmapped.append(f"{table.schema_name}.{table.table_name}.{col.name}")
    return unmapped


def _fallback_default_for_type(data_type: str) -> Any:
    dt = data_type.lower()
    if "bit" in dt or "bool" in dt:
        return False
    if any(k in dt for k in ("int", "decimal", "numeric", "float", "real", "money")):
        return 0
    return ""


# ---------------------------------------------------------------------------
# DDL & CSV Schema Parsers
# ---------------------------------------------------------------------------
_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:(?:\[?([A-Za-z_][A-Za-z0-9_]*)\]?\.)?\[?([A-Za-z_][A-Za-z0-9_]*)\]?)\s*\(",
    re.IGNORECASE,
)


def _split_sql_items(body: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    depth = 0
    in_quote: str | None = None
    for ch in body:
        if in_quote:
            cur.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ("'", '"'):
            in_quote = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            item = "".join(cur).strip()
            if item:
                items.append(item)
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _strip_ident(token: str) -> str:
    return token.strip().strip("[]\"`")


def parse_sql_ddl(
    ddl_text: str,
    *,
    schema_id: str,
    name: str,
    dialect: Dialect = "mssql",
    custom_ids: set[str] | None = None,
) -> SqlSchemaSpec:
    """Parse one or more CREATE TABLE statements into a SqlSchemaSpec with auto-mapped columns."""
    tables: list[SqlTableSpec] = []
    pos = 0
    while m := _CREATE_TABLE_RE.search(ddl_text, pos):
        schema_name = _strip_ident(m.group(1) or ("dbo" if dialect == "mssql" else "main"))
        table_name = _strip_ident(m.group(2))
        _check_ident(schema_name)
        _check_ident(table_name)
        # Find matching closing parenthesis for this CREATE TABLE body.
        idx = m.end()
        depth = 1
        in_quote: str | None = None
        while idx < len(ddl_text) and depth > 0:
            ch = ddl_text[idx]
            if in_quote:
                if ch == in_quote:
                    in_quote = None
            elif ch in ("'", '"'):
                in_quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            idx += 1
        if depth != 0:
            raise SqlGatewayError(f"Unclosed CREATE TABLE parenthesis for `{table_name}`.", "INVALID_SQL_SCHEMA", 422)
        body = ddl_text[m.end() : idx - 1]
        pos = idx

        cols: list[SqlColumnSpec] = []
        pk_cols: set[str] = set()
        fk_map: dict[str, str] = {}
        for item in _split_sql_items(body):
            upper = item.upper()
            if re.match(r"^(?:CONSTRAINT\s+\S+\s+)?PRIMARY\s+KEY", upper):
                pkm = re.search(r"\(([^)]+)\)", item)
                if pkm:
                    for p in pkm.group(1).split(","):
                        pk_cols.add(_strip_ident(p))
                continue
            if re.match(r"^(?:CONSTRAINT\s+\S+\s+)?FOREIGN\s+KEY", upper):
                fkm = re.search(r"FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+(?:\[?[A-Za-z0-9_]+\]?\.)?\[?([A-Za-z0-9_]+)\]?", item, re.IGNORECASE)
                if fkm:
                    fk_map[_strip_ident(fkm.group(1))] = _strip_ident(fkm.group(2))
                continue
            if re.match(r"^(?:CONSTRAINT|UNIQUE|CHECK|INDEX|KEY)\b", upper):
                continue

            cm = re.match(r"^(\[[^\]]+\]|\"[^\"]+\"|`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z0-9_]+)(?:\s*\(([^)]+)\))?(.*)$", item, re.DOTALL)
            if not cm:
                continue
            col_name = _strip_ident(cm.group(1))
            _check_ident(col_name)
            dtype = cm.group(2).lower()
            size_raw = (cm.group(3) or "").strip()
            rest = cm.group(4) or ""
            rest_upper = rest.upper()
            max_chars = int(size_raw.split(",")[0].strip()) if size_raw and size_raw.split(",")[0].strip().isdigit() else None
            is_pk = "PRIMARY KEY" in rest_upper
            nullable = False if ("NOT NULL" in rest_upper or is_pk) else True
            is_identity = "IDENTITY" in rest_upper or "AUTOINCREMENT" in rest_upper
            fk_m = re.search(r"REFERENCES\s+(?:\[?[A-Za-z0-9_]+\]?\.)?\[?([A-Za-z0-9_]+)\]?", rest, re.IGNORECASE)
            cols.append(
                SqlColumnSpec(
                    name=col_name,
                    data_type=dtype,
                    max_chars=max_chars,
                    nullable=nullable,
                    is_identity=is_identity,
                    is_primary_key=is_pk,
                    fk_table=fk_m.group(1) if fk_m else None,
                )
            )
        if not cols:
            raise SqlGatewayError(f"No columns found in CREATE TABLE `{table_name}`.", "INVALID_SQL_SCHEMA", 422)
        for col in cols:
            if col.name in pk_cols:
                col.is_primary_key = True
                col.nullable = False
            if col.name in fk_map and not col.fk_table:
                col.fk_table = fk_map[col.name]
        pk = next((c.name for c in cols if c.is_primary_key), cols[0].name)
        tables.append(SqlTableSpec(schema_name=schema_name, table_name=table_name, primary_key=pk, columns=cols))

    if not tables:
        raise SqlGatewayError("No CREATE TABLE statements found in the uploaded SQL DDL.", "INVALID_SQL_SCHEMA", 422)

    unmapped: list[str] = []
    for table in tables:
        unmapped.extend(_auto_map_table(table, custom_ids=custom_ids))
    return SqlSchemaSpec(
        id=schema_id,
        name=name,
        dialect=dialect,
        description=f"Imported from SQL DDL ({len(tables)} table{'s' if len(tables) != 1 else ''}).",
        source_format="ddl",
        tables=tables,
        unmapped_columns=unmapped,
    )


def parse_mssql_csv(
    csv_text: str,
    *,
    schema_id: str,
    name: str,
    dialect: Dialect = "mssql",
    custom_ids: set[str] | None = None,
) -> SqlSchemaSpec:
    """Parse SQL Server sys.columns CSV export (``schema,table,col_id,col_name,type,max_len,nullable,identity,fk_table``)."""
    reader = csv.reader(io.StringIO(csv_text.strip()))
    grouped: dict[tuple[str, str], list[SqlColumnSpec]] = {}
    for row_num, row in enumerate(reader, 1):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) < 7:
            raise SqlGatewayError(
                f"CSV line {row_num} must have at least 7 columns (schema,table,col_id,col_name,type,max_len,nullable).",
                "INVALID_SQL_SCHEMA",
                422,
            )
        if row_num == 1 and row[0].strip().lower() in {"schema", "schema_name"}:
            continue
        schema_name = row[0].strip() or "dbo"
        table_name = row[1].strip()
        col_name = row[3].strip()
        _check_ident(schema_name)
        _check_ident(table_name)
        _check_ident(col_name)
        dtype = row[4].strip().lower()
        try:
            raw_max = int(row[5].strip())
        except ValueError:
            raw_max = -1
        # In sys.columns, nvarchar/nchar report byte length (2 bytes per char).
        max_chars = None if raw_max <= 0 else (raw_max // 2 if dtype in {"nvarchar", "nchar"} else raw_max)
        nullable = row[6].strip().lower() in {"1", "true", "yes"}
        is_identity = len(row) > 7 and row[7].strip().lower() in {"1", "true", "yes"}
        fk_raw = row[8].strip() if len(row) > 8 else ""
        fk_table = None if not fk_raw or fk_raw.upper() == "NULL" else fk_raw
        grouped.setdefault((schema_name, table_name), []).append(
            SqlColumnSpec(
                name=col_name,
                data_type=dtype,
                max_chars=max_chars,
                nullable=nullable,
                is_identity=is_identity,
                is_primary_key=(len(grouped.get((schema_name, table_name), [])) == 0),
                fk_table=fk_table,
            )
        )
    if not grouped:
        raise SqlGatewayError("The uploaded CSV contained no table columns.", "INVALID_SQL_SCHEMA", 422)

    tables: list[SqlTableSpec] = []
    unmapped: list[str] = []
    for (schema_name, table_name), cols in grouped.items():
        pk = next((c.name for c in cols if c.is_primary_key), cols[0].name)
        table = SqlTableSpec(schema_name=schema_name, table_name=table_name, primary_key=pk, columns=cols)
        unmapped.extend(_auto_map_table(table, custom_ids=custom_ids))
        tables.append(table)
    return SqlSchemaSpec(
        id=schema_id,
        name=name,
        dialect=dialect,
        description=f"Imported from SQL CSV export ({len(tables)} table{'s' if len(tables) != 1 else ''}).",
        source_format="csv",
        tables=tables,
        unmapped_columns=unmapped,
    )


def _check_ident(name: str) -> None:
    if not _IDENT_RE.fullmatch(name):
        raise SqlGatewayError(f"Invalid SQL identifier: {name!r}.", "INVALID_SQL_SCHEMA", 422)


def _slugify(name: str) -> str:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    slug = re.sub(r"[^a-z0-9]+", "_", snake.lower()).strip("_")[:48]
    if not slug or not slug[0].isalpha():
        slug = "s_" + slug
    return slug


# ---------------------------------------------------------------------------
# Store (persists uploaded SQL schemas in <data_dir>/sql_schemas.json)
# ---------------------------------------------------------------------------
class SqlSchemaStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def _read(self) -> SqlSchemaStoreData:
        preset = build_bonc_mssql_preset()
        if not self._path.exists():
            return SqlSchemaStoreData(active_schema_id=preset.id, schemas=[preset])
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            data = SqlSchemaStoreData.model_validate(raw)
        except Exception:
            logger.warning("Corrupt %s; using BONC preset only", self._path, exc_info=True)
            return SqlSchemaStoreData(active_schema_id=preset.id, schemas=[preset])
        # The built-in BONC layout always comes from the code: a copy saved in this file would
        # otherwise hide fixes to it (which columns, what a new resume replaces).
        data.schemas = [s for s in data.schemas if s.id != preset.id]
        data.schemas.insert(0, preset)
        if not any(s.id == data.active_schema_id for s in data.schemas):
            data.active_schema_id = preset.id
        return data

    def _write(self, data: SqlSchemaStoreData) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(data.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def list_all(self) -> SqlSchemaStoreData:
        with self._lock:
            return self._read()

    def get(self, schema_id: str | None = None) -> SqlSchemaSpec:
        with self._lock:
            data = self._read()
            target_id = schema_id or data.active_schema_id
            for s in data.schemas:
                if s.id == target_id:
                    return s
            raise SqlGatewayError(f"SQL schema {target_id!r} was not found.", "SQL_SCHEMA_NOT_FOUND", 404)

    def set_active(self, schema_id: str) -> SqlSchemaStoreData:
        with self._lock:
            data = self._read()
            if not any(s.id == schema_id for s in data.schemas):
                raise SqlGatewayError(f"SQL schema {schema_id!r} was not found.", "SQL_SCHEMA_NOT_FOUND", 404)
            data.active_schema_id = schema_id
            self._write(data)
            return data

    def delete(self, schema_id: str) -> SqlSchemaStoreData:
        if schema_id == "bonc_mssql":
            raise SqlGatewayError("The built-in BONC preset cannot be deleted.", "CANNOT_DELETE_PRESET", 400)
        with self._lock:
            data = self._read()
            before = len(data.schemas)
            data.schemas = [s for s in data.schemas if s.id != schema_id]
            if len(data.schemas) == before:
                raise SqlGatewayError(f"SQL schema {schema_id!r} was not found.", "SQL_SCHEMA_NOT_FOUND", 404)
            if data.active_schema_id == schema_id:
                data.active_schema_id = "bonc_mssql"
            self._write(data)
            return data

    def import_schema(
        self,
        req: SqlSchemaImportRequest,
        *,
        actor: str | None = None,
        field_store: ProfileFieldStore | None = None,
    ) -> tuple[SqlSchemaSpec, list[str]]:
        schema_id = (req.id or _slugify(req.name)).lower()
        if not _SLUG_RE.fullmatch(schema_id):
            raise SqlGatewayError(f"Invalid schema id {schema_id!r}.", "INVALID_SQL_SCHEMA", 422)
        if schema_id == "bonc_mssql":
            raise SqlGatewayError("Cannot overwrite built-in `bonc_mssql` preset; choose another id.", "INVALID_SQL_SCHEMA", 422)

        custom_ids: set[str] = set()
        if field_store is not None:
            cfg = field_store.get()
            custom_ids = {f.id[len(CUSTOM_PREFIX) :] for f in cfg.fields if f.id.startswith(CUSTOM_PREFIX)}

        if req.format == "ddl":
            spec = parse_sql_ddl(req.content, schema_id=schema_id, name=req.name, dialect=req.dialect, custom_ids=custom_ids)
        elif req.format == "csv":
            spec = parse_mssql_csv(req.content, schema_id=schema_id, name=req.name, dialect=req.dialect, custom_ids=custom_ids)
        else:
            try:
                spec = SqlSchemaSpec.model_validate(json.loads(req.content))
            except Exception as exc:
                raise SqlGatewayError(f"Invalid JSON SQL schema: {exc}", "INVALID_SQL_SCHEMA", 422) from exc
            spec.id = schema_id
            spec.name = req.name
            spec.source_format = "json"
            for t in spec.tables:
                _check_ident(t.schema_name)
                _check_ident(t.table_name)
                for c in t.columns:
                    _check_ident(c.name)

        added_custom_fields: list[str] = []
        if req.sync_custom_fields and field_store is not None and spec.unmapped_columns:
            added_custom_fields = _sync_unmapped_to_custom_fields(spec, field_store, actor=actor)

        spec.updated_at = datetime.now(timezone.utc).isoformat()
        spec.updated_by = actor

        with self._lock:
            data = self._read()
            data.schemas = [s for s in data.schemas if s.id != spec.id]
            data.schemas.append(spec)
            data.active_schema_id = spec.id
            self._write(data)
        return spec, added_custom_fields


def _sync_unmapped_to_custom_fields(
    spec: SqlSchemaSpec, field_store: ProfileFieldStore, *, actor: str | None = None
) -> list[str]:
    """Create `custom.<col>` fields in ProfileFieldStore for unmapped columns in an uploaded SQL schema."""
    cfg = field_store.get()
    existing_ids = {f.id for f in cfg.fields}
    first_tab = cfg.tabs[0].id if cfg.tabs else "basic_details"
    added: list[str] = []
    updated_fields = list(cfg.fields)

    for t in spec.tables:
        if t.collection_source:
            continue
        for c in t.columns:
            if c.source or c.is_identity or c.is_primary_key:
                continue
            slug = _slugify(c.name)[:40]
            fid = CUSTOM_PREFIX + slug
            if fid in existing_ids:
                c.source = fid
                continue
            ftype = _sql_type_to_custom_type(c.data_type)
            label = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", c.name).replace("_", " ").strip().title()
            updated_fields.append(
                FieldDef(
                    id=fid,
                    tab=first_tab,
                    key=slug,
                    label=label[:60] or slug,
                    type=ftype,
                    enabled=True,
                    hint=f"Extract for SQL column {t.table_name}.{c.name} ({c.data_type}).",
                )
            )
            c.source = fid
            existing_ids.add(fid)
            added.append(fid)

    if added:
        field_store.save(ProfileFieldConfigUpdate(version=cfg.version, tabs=cfg.tabs, fields=updated_fields), actor=actor)
        spec.unmapped_columns = [u for u in spec.unmapped_columns if not any(u.endswith("." + f.split(".", 1)[1]) for f in added)]
    return added


def _sql_type_to_custom_type(dtype: str) -> Literal["text", "number", "date", "boolean"]:
    dt = dtype.lower()
    if "bit" in dt or "bool" in dt:
        return "boolean"
    if "date" in dt or "time" in dt:
        return "date"
    if any(k in dt for k in ("int", "decimal", "numeric", "float", "real", "money")):
        return "number"
    return "text"


# ---------------------------------------------------------------------------
# Value coercion & profile -> SQL rows mapper
# ---------------------------------------------------------------------------
_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def _iso_date(y: int, mo: int, d: int) -> str | None:
    try:
        return date(y, mo, d).isoformat()
    except ValueError:
        return None


def coerce_sql_date(value: Any) -> str | None:
    """Convert resume date text ('Oct 2022', '2021', '15/03/1998', '2020-05-01') to ISO YYYY-MM-DD."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    # A day the month doesn't have ("2002-02-30", "31/04/1999") is no date: SQL Server refuses it
    # and the whole profile save fails, so it becomes None (the column keeps its value).
    if m := re.fullmatch(r"((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})", s):
        return _iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    if m := re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-]((?:19|20)\d{2})", s):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return _iso_date(y, mo, d) or _iso_date(y, d, mo)
    if m := re.fullmatch(r"((?:19|20)\d{2})-(\d{1,2})", s):
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}-01"
    if m := re.fullmatch(r"(\d{1,2})[/-]((?:19|20)\d{2})", s):
        mo, y = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            return f"{y:04d}-{mo:02d}-01"
    if m := re.fullmatch(r"([A-Za-z]+)(?:[.,]?\s+|\.?\s*['’]\s*)((?:19|20)\d{2})", s):  # "Oct 2022", "Nov'2020"
        mo = _MONTHS.get(m.group(1).lower())
        if mo:
            return f"{int(m.group(2)):04d}-{mo:02d}-01"
    # A day with the month in words, as resumes write it: "20thNovember 1994", "20 Nov, 1994",
    # "Dec 05 2022", "June 29th, 2021".
    words = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b|(?<=\d)(?:st|nd|rd|th)(?=[A-Za-z])", " ", s, flags=re.IGNORECASE)
    words = re.sub(r"\s+", " ", words).strip()
    day_first = re.fullmatch(r"(\d{1,2})[\s\-./]*([A-Za-z]+)[.,]?[\s\-./,]*((?:19|20)\d{2})", words)
    month_first = re.fullmatch(r"([A-Za-z]+)[.,]?\s*(\d{1,2})\s*[,.]?\s+((?:19|20)\d{2})", words)
    parts = [m.group(1, 2, 3) for m in (day_first,) if m] + [m.group(2, 1, 3) for m in (month_first,) if m]
    for d_s, mo_s, y_s in parts:
        mo = _MONTHS.get(mo_s.lower())
        try:
            if mo:
                return date(int(y_s), mo, int(d_s)).isoformat()
        except ValueError:
            pass
    if m := re.fullmatch(r"(?:19|20)\d{2}", s):
        return f"{int(s):04d}-01-01"
    return None


_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def _is_date_type(data_type: str) -> bool:
    dt = data_type.lower()
    return "date" in dt or "time" in dt


def _coerce_sql_value(value: Any, col: SqlColumnSpec) -> Any:
    if value is None:
        return None
    dt = col.data_type.lower()
    if "bit" in dt or "bool" in dt:
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, (int, float)):
            return 1 if value else 0
        return 1 if str(value).strip().lower() in {"1", "true", "yes"} else 0
    if "int" in dt:
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return None
    if any(k in dt for k in ("decimal", "numeric", "float", "real", "money")):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if _is_date_type(dt):
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, str) and _TIMESTAMP_RE.match(value.strip()):
            stamp = value.strip()[:19].replace("T", " ")
            try:  # "2024-02-30 10:00" is no time either
                datetime.strptime(stamp[:16], "%Y-%m-%d %H:%M")
            except ValueError:
                return None
            return stamp
        return coerce_sql_date(value)
    text = ("\n" if col.name == "KeyOutcomes" else ", ").join(str(x) for x in value) if isinstance(value, list) else str(value)
    if col.max_chars and len(text) > col.max_chars:
        text = text[: col.max_chars]
    return text


def _dot_get(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _extract_addresses(canonical: dict[str, Any]) -> list[dict[str, Any]]:
    basic = canonical.get("basic_details") or {}
    out: list[dict[str, Any]] = []

    def norm_addr(addr: dict[str, Any], label: str, is_default: bool) -> dict[str, Any] | None:
        if not isinstance(addr, dict):
            return None
        fields = ("house_flat_building", "street_area_locality", "landmark", "city", "state", "country", "pincode")
        if not any(addr.get(f) for f in fields):
            return None
        return {
            "label": label,
            "line1": addr.get("house_flat_building") or addr.get("street_area_locality") or addr.get("city") or "",
            "line2": addr.get("street_area_locality") if addr.get("house_flat_building") else None,
            "landmark": addr.get("landmark"),
            "city": addr.get("city") or "",
            "state": addr.get("state") or "",
            "country": addr.get("country") or "",
            "pincode": addr.get("pincode") or "",
            "is_default": is_default,
        }

    if p := norm_addr(basic.get("primary_address") or {}, "Primary", True):
        out.append(p)
    for idx, add in enumerate(basic.get("additional_addresses") or [], 1):
        if a := norm_addr(add, f"Additional {idx}", bool(add.get("set_as_default_address"))):
            out.append(a)
    return out


_NEVER_UPDATED = frozenset({"CreatedOn", "CreatedAt"})


def _update_cols(table: SqlTableSpec, row: dict[str, Any]) -> dict[str, Any]:
    """The columns an UPDATE of an existing row sets: every value the profile has, plus NULL for an
    empty value of a column that a new resume replaces (``clear_when_empty``). Other empty values
    never wipe what is there (the user's email, bio, ...)."""
    clear = {c.name for c in table.columns if c.clear_when_empty and c.nullable}
    return {
        k: v
        for k, v in row.items()
        if (v is not None or k in clear) and k != table.primary_key and k != table.user_fk_column and k not in _NEVER_UPDATED
    }


def _repeated_middle_name_set(
    table: SqlTableSpec, row: dict[str, Any], dialect: Dialect
) -> tuple[str, list[Any]] | None:
    """An extra SET item for an UPDATE that writes the resume's name without a middle name:
    clear the stored middle name when it only repeats a word of the new first or last name.
    Sign-up's Middle "Sood", Last "Sood" with the resume's "Riya Sood" would otherwise show
    "Riya Sood Sood". A real middle name the resume leaves out is kept."""
    by_source = {c.source: c.name for c in table.columns if c.source}
    first = by_source.get("basic_details.first_name")
    middle = by_source.get("basic_details.middle_name")
    last = by_source.get("basic_details.last_name")
    if not (first and middle and last) or row.get(middle) is not None:
        return None
    if row.get(first) is None and row.get(last) is None:
        return None
    f, m, l = (_quote_ident(c, dialect) for c in (first, middle, last))
    ph = _placeholder(dialect)
    # SET expressions read the row's old values, so COALESCE falls back to the stored part the
    # resume did not give. pymssql formats the query with %, so its LIKE wildcards are %%.
    if dialect == "mssql":
        words = f"' ' + LOWER(COALESCE({ph}, {f}, '')) + ' ' + LOWER(COALESCE({ph}, {l}, '')) + ' '"
        pattern = f"'%% ' + LOWER({m}) + ' %%'"
    else:
        words = f"' ' || LOWER(COALESCE({ph}, {f}, '')) || ' ' || LOWER(COALESCE({ph}, {l}, '')) || ' '"
        pattern = f"'% ' || LOWER({m}) || ' %'"
    return f"{m} = CASE WHEN {words} LIKE {pattern} THEN NULL ELSE {m} END", [row.get(first), row.get(last)]


def _update_set(
    table: SqlTableSpec, row: dict[str, Any], dialect: Dialect
) -> tuple[str, list[Any]] | None:
    """SET clause and its parameters for updating an existing single-row table (see _update_cols)."""
    upd = _update_cols(table, row)
    items = [f"{_quote_ident(k, dialect)} = {_placeholder(dialect)}" for k in upd]
    params = list(upd.values())
    if extra := _repeated_middle_name_set(table, row, dialect):
        items.append(extra[0])
        params += extra[1]
    return (", ".join(items), params) if items else None


def _resolve_collection(canonical: dict[str, Any], source: str) -> list[dict[str, Any]]:
    if source == "basic_details._addresses":
        return _extract_addresses(canonical)
    if source == "education_and_experience._skills_flat":
        skills = (canonical.get("education_and_experience") or {}).get("skills") or {}
        out: list[dict[str, Any]] = []
        for tier in ("primary", "secondary"):
            for item in skills.get(tier) or []:
                if isinstance(item, dict) and item.get("name"):
                    # "Primary" / "Secondary", as the BONC website writes them: it does not show
                    # skills whose Kind is "primary" (its check is case-sensitive, SQL Server's is not).
                    out.append({**item, "tier": tier.capitalize()})
        return out
    items = _dot_get(canonical, source)
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _resolve_col_value(
    col: SqlColumnSpec,
    *,
    canonical: dict[str, Any],
    custom: dict[str, Any],
    item: dict[str, Any] | None,
    user_id: str,
    now_iso: str,
    index: int,
) -> Any:
    src = col.source
    raw: Any = None
    if src == "$user_id":
        raw = user_id
    elif src == "$uuid":
        raw = str(uuid.uuid4()).upper()
    elif src == "$now":
        raw = now_iso
    elif src == "$index":
        raw = index
    elif src and src.startswith("$const:"):
        raw = src[len("$const:") :]
    elif src and src.startswith(CUSTOM_PREFIX):
        raw = custom.get(src[len(CUSTOM_PREFIX) :])
    elif src and item is not None:
        raw = item.get(src) if "." not in src else _dot_get(canonical, src)
    elif src:
        raw = _dot_get(canonical, src)

    if col.value_map is not None and isinstance(raw, str):
        raw = col.value_map.get(raw, raw if raw in col.value_map.values() else None)
    coerced = _coerce_sql_value(raw, col)
    if coerced is None and not col.nullable and col.default_value is not None:
        coerced = _coerce_sql_value(col.default_value, col)
    if coerced is None and not col.nullable and _is_date_type(col.data_type):
        coerced = now_iso  # e.g. CreatedOn / CreatedAt: NOT NULL with no value from the resume
    return coerced


def map_profile_to_tables(
    canonical_profile: dict[str, Any],
    custom_values: dict[str, Any] | None,
    spec: SqlSchemaSpec,
    *,
    user_id: str | None = None,
) -> tuple[list[TableWriteSummary], list[SqlStatementPreview], list[str]]:
    """Map canonical extracted profile + custom values to table operations and parameterized SQL."""
    uid = (user_id or str(uuid.uuid4())).strip()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    custom = custom_values or {}
    summaries: list[TableWriteSummary] = []
    statements: list[SqlStatementPreview] = []
    warnings: list[str] = []

    for table in spec.tables:
        q_table = _quote_table(table, spec.dialect)
        if table.mode == "replace_children" and table.collection_source:
            items = _resolve_collection(canonical_profile, table.collection_source)
            rows: list[dict[str, Any]] = []
            for idx, item in enumerate(items):
                row: dict[str, Any] = {}
                for col in table.columns:
                    if col.is_identity:
                        continue
                    val = _resolve_col_value(
                        col, canonical=canonical_profile, custom=custom, item=item, user_id=uid, now_iso=now_iso, index=idx
                    )
                    if val is None and not col.nullable:
                        val = _coerce_sql_value(_fallback_default_for_type(col.data_type), col)
                    row[col.name] = val
                rows.append(row)

            # Cleanup previous rows for this user when user_fk_column is set (also with no new rows
            # when the table is replaced fully: a resume without languages removes the old ones).
            if table.user_fk_column and (items or table.clear_when_empty):
                fk_q = _quote_ident(table.user_fk_column, spec.dialect)
                ph = _placeholder(spec.dialect)
                if table.replace_strategy == "soft_delete" and table.soft_delete_column:
                    sd_q = _quote_ident(table.soft_delete_column, spec.dialect)
                    statements.append(
                        SqlStatementPreview(
                            table=f"{table.schema_name}.{table.table_name}",
                            operation="soft_delete_previous",
                            sql=f"UPDATE {q_table} SET {sd_q} = 1 WHERE {fk_q} = {ph} AND {sd_q} = 0;",
                            params=[uid],
                        )
                    )
                else:
                    statements.append(
                        SqlStatementPreview(
                            table=f"{table.schema_name}.{table.table_name}",
                            operation="delete_previous",
                            sql=f"DELETE FROM {q_table} WHERE {fk_q} = {ph};",
                            params=[uid],
                        )
                    )

            for row in rows:
                cols_sql = ", ".join(_quote_ident(k, spec.dialect) for k in row)
                phs = ", ".join(_placeholder(spec.dialect) for _ in row)
                statements.append(
                    SqlStatementPreview(
                        table=f"{table.schema_name}.{table.table_name}",
                        operation="insert",
                        sql=f"INSERT INTO {q_table} ({cols_sql}) VALUES ({phs});",
                        params=list(row.values()),
                    )
                )
            summaries.append(
                TableWriteSummary(
                    table=f"{table.schema_name}.{table.table_name}",
                    operation="replace_children",
                    rows_affected=len(rows),
                    rows=rows,
                )
            )
        else:
            # upsert_user / single-row table
            row_all: dict[str, Any] = {}
            has_data = False
            for col in table.columns:
                if col.is_identity:
                    continue
                val = _resolve_col_value(
                    col, canonical=canonical_profile, custom=custom, item=None, user_id=uid, now_iso=now_iso, index=0
                )
                if col.source and not col.source.startswith("$") and val is not None:
                    has_data = True
                row_all[col.name] = val

            if not has_data:
                summaries.append(
                    TableWriteSummary(
                        table=f"{table.schema_name}.{table.table_name}",
                        operation="skipped_empty",
                        rows_affected=0,
                        rows=[],
                    )
                )
                continue

            # For UPDATE on existing user row, only set non-null mapped columns (never wipe user's email/bio with NULL),
            # and NULL for the resume's own fields it no longer has (clear_when_empty).
            update_cols = _update_cols(table, row_all)
            update_set = _update_set(table, row_all, spec.dialect)
            if update_set and table.user_fk_column:
                set_sql, set_params = update_set
                where_col = _quote_ident(table.user_fk_column, spec.dialect)
                statements.append(
                    SqlStatementPreview(
                        table=f"{table.schema_name}.{table.table_name}",
                        operation="upsert_user",
                        sql=f"UPDATE {q_table} SET {set_sql} WHERE {where_col} = {_placeholder(spec.dialect)};",
                        params=[*set_params, uid],
                    )
                )
            summaries.append(
                TableWriteSummary(
                    table=f"{table.schema_name}.{table.table_name}",
                    operation="upsert_user",
                    rows_affected=1 if update_cols else 0,
                    rows=[row_all],
                )
            )

    if spec.unmapped_profile_fields:
        warnings.append(
            f"{len(spec.unmapped_profile_fields)} extracted profile section(s) have no column in `{spec.id}` and are returned in JSON only."
        )
    return summaries, statements, warnings


_MSSQL_ROWS_PER_INSERT = 100  # well under SQL Server's 1000 rows / 2100 parameters per statement


def _mssql_param(value: Any, data_type: str) -> Any:
    """Send dates to SQL Server as datetime objects: a 'YYYY-MM-DD hh:mm:ss' string in a `datetime`
    column is read according to the session's DATEFORMAT, which can swap day and month."""
    if isinstance(value, str) and _is_date_type(data_type):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                pass
    return value


def _quote_ident(name: str, dialect: Dialect) -> str:
    _check_ident(name)
    return f"[{name}]" if dialect == "mssql" else f'"{name}"'


def _quote_table(table: SqlTableSpec, dialect: Dialect) -> str:
    if dialect == "sqlite":
        return _quote_ident(table.table_name, "sqlite")
    return f"{_quote_ident(table.schema_name, dialect)}.{_quote_ident(table.table_name, dialect)}"


def _placeholder(dialect: Dialect) -> str:
    return "%s" if dialect in ("mssql", "postgres", "mysql") else "?"


# ---------------------------------------------------------------------------
# Sandbox SQLite Runner (creates tables, writes rows, queries them back)
# ---------------------------------------------------------------------------
def _sqlite_type(dtype: str) -> str:
    dt = dtype.lower()
    if "bit" in dt or "bool" in dt or "int" in dt:
        return "INTEGER"
    if any(k in dt for k in ("decimal", "numeric", "float", "real", "money")):
        return "REAL"
    return "TEXT"


def _execute_sqlite(
    db_path: Path,
    lock: threading.Lock,
    canonical_profile: dict[str, Any],
    custom_values: dict[str, Any] | None,
    spec: SqlSchemaSpec,
    *,
    user_id: str,
    target: Literal["sandbox_sqlite", "database"] = "sandbox_sqlite",
    reset_tables: bool = False,
) -> SqlExecutionResult:
    """Create missing SQLite tables and execute mapped profile writes in a single transaction."""
    sqlite_spec = spec.model_copy(update={"dialect": "sqlite"})
    summaries, statements, warnings = map_profile_to_tables(
        canonical_profile, custom_values, sqlite_spec, user_id=user_id
    )

    with lock:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.cursor()
            for table in sqlite_spec.tables:
                tq = _quote_ident(table.table_name, "sqlite")
                if reset_tables:
                    cur.execute(f"DROP TABLE IF EXISTS {tq};")
                col_defs: list[str] = []
                for col in table.columns:
                    _check_ident(col.name)
                    cq = _quote_ident(col.name, "sqlite")
                    pk_part = " PRIMARY KEY" if col.is_primary_key else ""
                    null_part = " NOT NULL" if not col.nullable and not col.is_primary_key else ""
                    col_defs.append(f"{cq} {_sqlite_type(col.data_type)}{pk_part}{null_part}")
                cur.execute(f"CREATE TABLE IF NOT EXISTS {tq} ({', '.join(col_defs)});")

            summary_by_name = {s.table: s for s in summaries}
            for table in sqlite_spec.tables:
                full_name = f"{table.schema_name}.{table.table_name}"
                summary = summary_by_name.get(full_name)
                if not summary or summary.operation == "skipped_empty":
                    continue
                tq = _quote_ident(table.table_name, "sqlite")
                if table.mode == "replace_children":
                    if table.user_fk_column and (summary.rows or table.clear_when_empty):
                        fk_q = _quote_ident(table.user_fk_column, "sqlite")
                        if table.replace_strategy == "soft_delete" and table.soft_delete_column:
                            sd_q = _quote_ident(table.soft_delete_column, "sqlite")
                            cur.execute(f"UPDATE {tq} SET {sd_q} = 1 WHERE {fk_q} = ? AND {sd_q} = 0;", (user_id,))
                        else:
                            cur.execute(f"DELETE FROM {tq} WHERE {fk_q} = ?;", (user_id,))
                    for row in summary.rows:
                        cols_sql = ", ".join(_quote_ident(k, "sqlite") for k in row)
                        phs = ", ".join("?" for _ in row)
                        cur.execute(f"INSERT INTO {tq} ({cols_sql}) VALUES ({phs});", list(row.values()))
                else:
                    row = summary.rows[0]
                    where_col = table.user_fk_column or table.primary_key
                    wq = _quote_ident(where_col, "sqlite")
                    cur.execute(f"SELECT 1 FROM {tq} WHERE {wq} = ? LIMIT 1;", (user_id,))
                    exists = cur.fetchone() is not None
                    if exists:
                        if update_set := _update_set(table, row, "sqlite"):
                            set_sql, set_params = update_set
                            cur.execute(f"UPDATE {tq} SET {set_sql} WHERE {wq} = ?;", [*set_params, user_id])
                    else:
                        cols_sql = ", ".join(_quote_ident(k, "sqlite") for k in row)
                        phs = ", ".join("?" for _ in row)
                        cur.execute(f"INSERT INTO {tq} ({cols_sql}) VALUES ({phs});", list(row.values()))

            queried_back: dict[str, list[dict[str, Any]]] = {}
            if target == "sandbox_sqlite":
                for table in sqlite_spec.tables:
                    tq = _quote_ident(table.table_name, "sqlite")
                    where_col = table.user_fk_column or table.primary_key
                    wq = _quote_ident(where_col, "sqlite")
                    if table.soft_delete_column:
                        sd_q = _quote_ident(table.soft_delete_column, "sqlite")
                        cur.execute(f"SELECT * FROM {tq} WHERE {wq} = ? AND {sd_q} = 0;", (user_id,))
                    else:
                        cur.execute(f"SELECT * FROM {tq} WHERE {wq} = ?;", (user_id,))
                    queried_back[f"{table.schema_name}.{table.table_name}"] = [dict(r) for r in cur.fetchall()]
            conn.commit()
        except sqlite3.Error as exc:  # e.g. a schema column the table lacks, or a NOT NULL value
            conn.rollback()
            code = "SANDBOX_WRITE_FAILED" if target == "sandbox_sqlite" else "DB_WRITE_FAILED"
            label = "Sandbox" if target == "sandbox_sqlite" else "Database"
            logger.warning("%s SQLite write failed: %s", label, exc)
            raise SqlGatewayError(f"{label} write failed: {exc}. Nothing was written.", code, 422) from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    return SqlExecutionResult(
        schema_id=spec.id,
        schema_name=spec.name,
        dialect="sqlite",
        target=target,
        saved=True,
        user_id=user_id,
        tables=summaries,
        statements=statements,
        unmapped_profile_fields=spec.unmapped_profile_fields,
        warnings=warnings,
        queried_back=queried_back,
    )


class SqliteSandboxRunner:
    """Isolated local SQLite database for testing schema mappings and SQL writes without touching Prod."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()

    def execute(
        self,
        canonical_profile: dict[str, Any],
        custom_values: dict[str, Any] | None,
        spec: SqlSchemaSpec,
        *,
        user_id: str,
        reset_tables: bool = False,
    ) -> SqlExecutionResult:
        return _execute_sqlite(
            self._db_path,
            self._lock,
            canonical_profile,
            custom_values,
            spec,
            user_id=user_id,
            target="sandbox_sqlite",
            reset_tables=reset_tables,
        )


# ---------------------------------------------------------------------------
# Direct Database Writer (MSSQL via pymssql + SQLite via sqlite3)
# ---------------------------------------------------------------------------
def _parse_mssql_url(url: str) -> tuple[str, int, str, str, str]:
    """Parse mssql://user:password@host:port/db tolerating unescaped @ or # in passwords."""
    _, rest = url.split("://", 1)
    if "@" not in rest:
        raise SqlGatewayError("LEGAL_PROFILE_DB_URL must include credentials and host.", "INVALID_DB_URL", 500)
    userinfo, host_db = rest.rsplit("@", 1)
    if ":" in userinfo:
        raw_user, raw_pass = userinfo.split(":", 1)
    else:
        raw_user, raw_pass = userinfo, ""
    if "/" not in host_db:
        raise SqlGatewayError("LEGAL_PROFILE_DB_URL must include a database name.", "INVALID_DB_URL", 500)
    host_port, db_part = host_db.split("/", 1)
    database = db_part.split("?", 1)[0].strip()
    if not database:
        raise SqlGatewayError("LEGAL_PROFILE_DB_URL must include a database name.", "INVALID_DB_URL", 500)
    if ":" in host_port:
        host, port_str = host_port.rsplit(":", 1)
        port = int(port_str)
    else:
        host, port = host_port, 1433
    return host, port, unquote(raw_user), unquote(raw_pass), database


class ProfileDbWriter:
    """Writes mapped profile rows directly to the configured MSSQL or SQLite database."""

    _TABLE_CACHE_TTL_S = 300.0

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._sqlite_lock = threading.Lock()
        self._table_cache_lock = threading.Lock()
        self._table_cache: dict[str, tuple[float, set[tuple[str, str]]]] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self._settings.profile_db_url and self._settings.profile_db_url.strip())

    @property
    def database_name(self) -> str | None:
        """The database this writer saves to ("RN_BoncNetwork_Prod"; a SQLite file's name), without
        the login, password or host: safe to show, so a page can say which database it writes."""
        url = (self._settings.profile_db_url or "").strip()
        if not url:
            return None
        if url.startswith("sqlite:///"):
            return Path(url[len("sqlite:///") :]).stem or None
        try:
            return _parse_mssql_url(url)[4] or None
        except Exception:
            return None

    def _validate_mssql_user_id(self, spec: SqlSchemaSpec, user_id: str) -> str:
        bonc_tbl = next((t for t in spec.tables if t.table_name == "BoncUser"), None)
        if bonc_tbl is not None:
            uid_col = next((c for c in bonc_tbl.columns if c.name == (bonc_tbl.user_fk_column or bonc_tbl.primary_key)), None)
            if uid_col and "uniqueidentifier" in uid_col.data_type.lower():
                try:
                    return str(uuid.UUID(user_id)).upper()
                except ValueError as exc:
                    raise SqlGatewayError(
                        "Invalid `user_id`: expected a UUID (UserRowId).", "INVALID_USER_ID", 422
                    ) from exc
        return user_id

    def _get_existing_tables(self, cur, url: str) -> set[tuple[str, str]]:
        now = time.monotonic()
        with self._table_cache_lock:
            hit = self._table_cache.get(url)
            if hit and hit[0] > now:
                return hit[1]
        cur.execute("SELECT s.name AS sname, t.name AS tname FROM sys.tables t JOIN sys.schemas s ON t.schema_id = s.schema_id")
        tables = {(r["sname"].lower(), r["tname"].lower()) for r in cur.fetchall()}
        with self._table_cache_lock:
            self._table_cache[url] = (now + self._TABLE_CACHE_TTL_S, tables)
        return tables

    def _invalidate_table_cache(self, url: str) -> None:
        with self._table_cache_lock:
            self._table_cache.pop(url, None)

    def _open_mssql(self, url: str):
        try:
            return self._connect_mssql(url)
        except SqlGatewayError:
            raise
        except Exception as exc:  # network, firewall, login, TLS: say so instead of "unexpected error"
            logger.warning("Could not connect to the profile database: %s", exc)  # host details: log only
            raise SqlGatewayError(
                "Could not connect to the database. Check LEGAL_PROFILE_DB_URL and that this server can reach "
                "it on its port (usually 1433). Nothing was written.",
                "DB_UNREACHABLE",
                503,
            ) from exc

    @staticmethod
    def _unreachable_midway(exc: Exception) -> SqlGatewayError | None:
        """The DB_UNREACHABLE error for a connection lost after it opened (a query timing out, the
        server dropping it); None for anything else. Such a failure is the network's, not the profile's:
        a caller may try again (whatever was not committed is rolled back)."""
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        text = str(exc).lower()
        if code not in _MSSQL_CONNECTION_LOST_CODES and not any(m in text for m in _MSSQL_CONNECTION_LOST_TEXT):
            return None
        logger.warning("Lost the connection to the profile database: %s", exc)  # host details: log only
        return SqlGatewayError(
            "Lost the connection to the database (it stopped answering). Nothing was written; try again.",
            "DB_UNREACHABLE",
            503,
        )

    def connect_for_read(self) -> tuple[Any, Literal["mssql", "sqlite"]]:
        """A connection to ``LEGAL_PROFILE_DB_URL`` for reads (e.g. careers job applications), and its dialect.
        The caller closes it and only reads: nothing is committed."""
        if not self.is_configured:
            raise SqlGatewayError(
                "No database is configured (set LEGAL_PROFILE_DB_URL).", "DB_NOT_CONFIGURED", 503
            )
        url = self._settings.profile_db_url.strip()
        if url.startswith("sqlite:///"):
            return sqlite3.connect(Path(url[len("sqlite:///") :])), "sqlite"
        if url.startswith(("mssql://", "mssql+pymssql://")):
            return self._open_mssql(url), "mssql"
        raise SqlGatewayError(
            "Unsupported LEGAL_PROFILE_DB_URL scheme. Use `mssql://...` or `sqlite:///...`.", "UNSUPPORTED_DB_URL", 500
        )

    def connect_for_write(self) -> tuple[Any, Literal["mssql", "sqlite"]]:
        """A connection to ``LEGAL_PROFILE_DB_URL`` for a small write of its own (not a profile save),
        and its dialect. Not in autocommit: the caller commits or rolls back, and closes it."""
        return self.connect_for_read()

    def preflight(self, spec: SqlSchemaSpec, *, user_id: str) -> None:
        """Fail fast before running OCR/LLM extraction when DB is unreachable or user_id is missing."""
        if not self.is_configured:
            raise SqlGatewayError(
                "Direct database persistence is not configured (set LEGAL_PROFILE_DB_URL).",
                "DB_NOT_CONFIGURED",
                503,
            )
        url = self._settings.profile_db_url.strip()
        if not url.startswith(("mssql://", "mssql+pymssql://")):
            return
        uid = self._validate_mssql_user_id(spec, user_id)
        bonc_tbl = next((t for t in spec.tables if t.table_name == "BoncUser"), None)
        conn = self._open_mssql(url)
        try:
            cur = conn.cursor(as_dict=True)
            existing_tables = self._get_existing_tables(cur, url)
            if bonc_tbl is not None and (bonc_tbl.schema_name.lower(), bonc_tbl.table_name.lower()) in existing_tables:
                bonc_qt = _quote_table(bonc_tbl, "mssql")
                bonc_wq = _quote_ident(bonc_tbl.user_fk_column or bonc_tbl.primary_key, "mssql")
                cur.execute(f"SELECT TOP 1 1 AS found FROM {bonc_qt} WHERE {bonc_wq} = %s", (uid,))
                if cur.fetchone() is None:
                    raise SqlGatewayError(
                        f"No BONC user with UserRowId {uid!r}. Nothing was written.", "USER_NOT_FOUND", 404
                    )
        except SqlGatewayError:
            raise
        except Exception as exc:
            lost = self._unreachable_midway(exc)
            if lost is None:
                raise
            raise lost from exc
        finally:
            _close_quietly(conn)

    def write(
        self,
        canonical_profile: dict[str, Any],
        custom_values: dict[str, Any] | None,
        spec: SqlSchemaSpec,
        *,
        user_id: str,
    ) -> SqlExecutionResult:
        if not self.is_configured:
            raise SqlGatewayError(
                "Direct database persistence is not configured (set LEGAL_PROFILE_DB_URL).",
                "DB_NOT_CONFIGURED",
                503,
            )
        url = self._settings.profile_db_url.strip()
        if url.startswith("sqlite:///"):
            db_file = Path(url[len("sqlite:///") :])
            return _execute_sqlite(
                db_file,
                self._sqlite_lock,
                canonical_profile,
                custom_values,
                spec,
                user_id=user_id,
                target="database",
            )

        if url.startswith(("mssql://", "mssql+pymssql://")):
            return self._write_mssql(url, canonical_profile, custom_values, spec, user_id=user_id)

        raise SqlGatewayError(
            "Unsupported LEGAL_PROFILE_DB_URL scheme. Use `mssql://...` or `sqlite:///...`.",
            "UNSUPPORTED_DB_URL",
            500,
        )

    def _connect_mssql(self, url: str):
        try:
            import pymssql  # type: ignore[import-not-found]
        except ImportError as exc:
            raise SqlGatewayError("pymssql is required for MSSQL database writes.", "DB_DRIVER_MISSING", 500) from exc

        host, port, user, password, database = _parse_mssql_url(url)
        return pymssql.connect(
            server=host,
            port=port,
            user=user,
            password=password,
            database=database,
            login_timeout=self._settings.profile_db_timeout_s,
            timeout=self._settings.profile_db_timeout_s,
            autocommit=False,
        )

    def _write_mssql(
        self,
        url: str,
        canonical_profile: dict[str, Any],
        custom_values: dict[str, Any] | None,
        spec: SqlSchemaSpec,
        *,
        user_id: str,
    ) -> SqlExecutionResult:
        t_start = time.perf_counter()
        mssql_spec = spec.model_copy(update={"dialect": "mssql"})
        user_id = self._validate_mssql_user_id(mssql_spec, user_id)
        bonc_tbl = next((t for t in mssql_spec.tables if t.table_name == "BoncUser"), None)

        summaries, statements, warnings = map_profile_to_tables(
            canonical_profile, custom_values, mssql_spec, user_id=user_id
        )
        summary_by_name = {s.table: s for s in summaries}

        conn = self._open_mssql(url)
        try:
            cur = conn.cursor(as_dict=True)
            existing_tables = self._get_existing_tables(cur, url)

            # Always verify BoncUser exists before touching child tables, even if BoncUser itself has no updates.
            bonc_verified = False
            if bonc_tbl is not None and (bonc_tbl.schema_name.lower(), bonc_tbl.table_name.lower()) in existing_tables:
                bonc_qt = _quote_table(bonc_tbl, "mssql")
                bonc_wq = _quote_ident(bonc_tbl.user_fk_column or bonc_tbl.primary_key, "mssql")
                cur.execute(f"SELECT TOP 1 1 AS found FROM {bonc_qt} WHERE {bonc_wq} = %s", (user_id,))
                if cur.fetchone() is None:
                    # The account (email, phone, ...) is created by BONC sign-up, never here. Writing addresses or
                    # experience for a user that doesn't exist would leave orphan rows, so stop before anything is written.
                    raise SqlGatewayError(
                        f"No BONC user with UserRowId {user_id!r}. Nothing was written.", "USER_NOT_FOUND", 404
                    )
                bonc_verified = True

            for table in mssql_spec.tables:
                full_name = f"{table.schema_name}.{table.table_name}"
                if (table.schema_name.lower(), table.table_name.lower()) not in existing_tables:
                    warnings.append(f"Skipped `{full_name}`: table does not exist in target database.")
                    continue
                summary = summary_by_name.get(full_name)
                if not summary or summary.operation == "skipped_empty":
                    continue
                qt = _quote_table(table, "mssql")
                col_types = {c.name: c.data_type for c in table.columns}

                def params(row: dict[str, Any]) -> tuple[Any, ...]:
                    return tuple(_mssql_param(v, col_types.get(k, "")) for k, v in row.items())

                if table.mode == "replace_children":
                    if table.user_fk_column and (summary.rows or table.clear_when_empty):
                        fk_q = _quote_ident(table.user_fk_column, "mssql")
                        if table.replace_strategy == "soft_delete" and table.soft_delete_column:
                            sd_q = _quote_ident(table.soft_delete_column, "mssql")
                            cur.execute(f"UPDATE {qt} SET {sd_q} = 1 WHERE {fk_q} = %s AND {sd_q} = 0", (user_id,))
                        else:
                            cur.execute(f"DELETE FROM {qt} WHERE {fk_q} = %s", (user_id,))
                    # One multi-row INSERT per table instead of one per row: each statement is a network
                    # round trip (~50 ms to staging), and a resume has ~25 child rows. Every row of a table
                    # has the same columns. SQL Server allows 1000 rows per VALUES list.
                    rows = summary.rows
                    for start in range(0, len(rows), _MSSQL_ROWS_PER_INSERT):
                        chunk = rows[start : start + _MSSQL_ROWS_PER_INSERT]
                        cols_sql = ", ".join(_quote_ident(k, "mssql") for k in chunk[0])
                        one = "(" + ", ".join("%s" for _ in chunk[0]) + ")"
                        cur.execute(
                            f"INSERT INTO {qt} ({cols_sql}) VALUES {', '.join([one] * len(chunk))}",
                            tuple(v for row in chunk for v in params(row)),
                        )
                else:
                    row = summary.rows[0]
                    where_col = table.user_fk_column or table.primary_key
                    wq = _quote_ident(where_col, "mssql")
                    upd = _update_cols(table, row)
                    if bonc_verified and table.table_name == "BoncUser":
                        if upd:
                            set_sql = ", ".join(f"{_quote_ident(k, 'mssql')} = %s" for k in upd)
                            set_params = list(params(upd))
                            if extra := _repeated_middle_name_set(table, row, "mssql"):
                                set_sql += ", " + extra[0]
                                set_params += [_mssql_param(v, "nvarchar") for v in extra[1]]
                            cur.execute(f"UPDATE {qt} SET {set_sql} WHERE {wq} = %s", (*set_params, user_id))
                    elif upd and table.table_name != "BoncUser":
                        # Atomic single-round-trip upsert: avoids a separate SELECT TOP 1 RTT per table.
                        set_sql = ", ".join(f"{_quote_ident(k, 'mssql')} = %s" for k in upd)
                        cols_sql = ", ".join(_quote_ident(k, "mssql") for k in row)
                        phs = ", ".join("%s" for _ in row)
                        cur.execute(
                            f"UPDATE {qt} SET {set_sql} WHERE {wq} = %s; "
                            f"IF @@ROWCOUNT = 0 INSERT INTO {qt} ({cols_sql}) VALUES ({phs});",
                            (*params(upd), user_id, *params(row)),
                        )
                    else:
                        cur.execute(f"SELECT TOP 1 1 AS found FROM {qt} WHERE {wq} = %s", (user_id,))
                        exists = cur.fetchone() is not None
                        if exists:
                            if upd:
                                set_sql = ", ".join(f"{_quote_ident(k, 'mssql')} = %s" for k in upd)
                                cur.execute(f"UPDATE {qt} SET {set_sql} WHERE {wq} = %s", (*params(upd), user_id))
                        elif table.table_name != "BoncUser":
                            cols_sql = ", ".join(_quote_ident(k, "mssql") for k in row)
                            phs = ", ".join("%s" for _ in row)
                            cur.execute(f"INSERT INTO {qt} ({cols_sql}) VALUES ({phs})", params(row))
                        else:
                            raise SqlGatewayError(
                                f"No BONC user with UserRowId {user_id!r}. Nothing was written.", "USER_NOT_FOUND", 404
                            )
            conn.commit()
            logger.info(
                "MSSQL direct DB write finished in %.3fs (schema=%s, tables=%d)",
                time.perf_counter() - t_start,
                spec.id,
                sum(1 for s in summaries if s.operation != "skipped_empty"),
            )
        except SqlGatewayError:
            conn.rollback()
            raise
        except Exception as exc:
            lost = self._unreachable_midway(exc)
            if lost is not None:  # the server rolls back what was not committed; a rollback here would fail too
                _close_quietly(conn)
                raise lost from exc
            conn.rollback()
            self._invalidate_table_cache(url)
            logger.exception("MSSQL profile write failed")
            raise SqlGatewayError(f"Database write failed: {exc}", "DB_WRITE_FAILED", 502) from exc
        finally:
            _close_quietly(conn)

        return SqlExecutionResult(
            schema_id=spec.id,
            schema_name=spec.name,
            dialect="mssql",
            target="database",
            saved=True,
            user_id=user_id,
            tables=summaries,
            statements=statements,
            unmapped_profile_fields=spec.unmapped_profile_fields,
            warnings=warnings,
        )
