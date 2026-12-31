"""Database package — composed from domain-specific mixins.

Usage unchanged: ``from oncofiles.database import Database``
"""

from __future__ import annotations

from ._access_log import DashboardAccessLogMixin
from ._account_prefs import AccountPrefsMixin
from ._admin_events import AdminEventsMixin
from ._admin_suggestions import AdminSuggestionsMixin
from ._adoption import AdoptionMixin
from ._analytics import AnalyticsMixin
from ._artifacts import ArtifactsMixin
from ._auto_extract import AutoExtractMixin
from ._base import DatabaseBase
from ._builder_keys import BuilderKeysMixin
from ._calendar import CalendarMixin
from ._calendar_sources import CalendarSourcesMixin
from ._care_workspace import CareWorkspaceMixin
from ._chat import ChatHistoryMixin
from ._chat_statements import ChatStatementsMixin
from ._chat_trace import ChatTraceMixin
from ._clinical import ClinicalMixin
from ._clinical_records import ClinicalRecordsMixin
from ._conversations import ConversationMixin
from ._curated import CuratedMixin
from ._device_facts import DeviceFactsMixin
from ._device_sources import DeviceSourcesMixin
from ._discovery import DiscoveryMixin
from ._documents import DocumentMixin
from ._dtc_genetics import DtcGeneticsMixin
from ._exercises import ExercisesMixin
from ._fact_review import FactReviewMixin
from ._facts import FactsMixin
from ._gmail import GmailMixin
from ._hard_extract import HardExtractMixin
from ._hard_facts import HardFactsMixin
from ._inbound import InboundAddressMixin
from ._inbound_claimed import InboundClaimedJobsMixin
from ._inbound_jobs import InboundJobsMixin
from ._inbound_quarantine import InboundQuarantineMixin
from ._lesion_links import LesionLinksMixin
from ._lifecycle_mail import LifecycleMailMixin
from ._llm_usage import LlmUsageMixin
from ._members import PatientMembersMixin
from ._ocr_cache import OcrCacheMixin
from ._onboarding import OnboardingEventsMixin
from ._onboarding_state import OnboardingStateMixin
from ._operational import OperationalMixin
from ._outreach import OutreachMixin
from ._patients import PatientsMixin
from ._prompt_log import PromptLogMixin
from ._public_links import PublicLinksMixin
from ._trials import TrialsMixin
from ._usage import UsageDailyMixin
from ._verification import FactVerificationMixin
from ._withings import WithingsMixin


class Database(
    DocumentMixin,
    ConversationMixin,
    ClinicalMixin,
    ClinicalRecordsMixin,
    FactsMixin,
    FactVerificationMixin,
    DeviceFactsMixin,
    ChatStatementsMixin,
    AdminEventsMixin,
    AdminSuggestionsMixin,
    DeviceSourcesMixin,
    WithingsMixin,
    DtcGeneticsMixin,
    FactReviewMixin,
    AutoExtractMixin,
    LesionLinksMixin,
    OutreachMixin,
    CareWorkspaceMixin,
    ArtifactsMixin,
    ExercisesMixin,
    HardFactsMixin,
    HardExtractMixin,
    GmailMixin,
    CalendarMixin,
    CalendarSourcesMixin,
    OperationalMixin,
    OnboardingEventsMixin,
    OnboardingStateMixin,
    CuratedMixin,
    PatientsMixin,
    PromptLogMixin,
    AnalyticsMixin,
    DashboardAccessLogMixin,
    InboundAddressMixin,
    InboundJobsMixin,
    InboundClaimedJobsMixin,
    InboundQuarantineMixin,
    TrialsMixin,
    LifecycleMailMixin,
    PatientMembersMixin,
    PublicLinksMixin,
    BuilderKeysMixin,
    ChatHistoryMixin,
    ChatTraceMixin,
    OcrCacheMixin,
    UsageDailyMixin,
    LlmUsageMixin,
    DiscoveryMixin,
    AdoptionMixin,
    AccountPrefsMixin,
    DatabaseBase,
):
    """Async database for document metadata: a local SQLite file via aiosqlite (#617)."""


__all__ = ["Database"]
