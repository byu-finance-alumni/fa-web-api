"""ORM models.

Importing this package registers every model on ``Base.metadata`` so that
string-based relationships resolve and tooling can discover the full mapping.
Add new model modules to the imports below as they're built.
"""

from app.models.alert_delivery import AlertDeliveryConfig
from app.models.alert_template import AlertMessageTemplate
from app.models.alumni import Alumni
from app.models.audit import AuditLog
from app.models.contact import AlumniContactInfo
from app.models.crm import Attachment, FollowUpTask, Interaction, Survey
from app.models.custom_engagement import CustomEngagement
from app.models.data_source import DataSource
from app.models.donation import Donation
from app.models.duplicate import DuplicateCandidate
from app.models.employment import (
    CurrentEmployment,
    EducationHistory,
    EmploymentHistory,
)
from app.models.engagement import (
    AlumniEngagement,
    AlumniProgramEngagement,
    FinanceSocietyLeadership,
)
from app.models.engineer_action import EngineerActionLog
from app.models.event import Event, EventAttendance
from app.models.login_attempt import LoginAttempt
from app.models.login_event import LoginEvent
from app.models.login_failure import LoginFailure
from app.models.login_ip_block import LoginIpBlock
from app.models.maintenance import MaintenanceMode
from app.models.new_people import (
    NewPeopleInvite,
    NewPeopleSurveyLink,
    NewPersonSubmission,
)
from app.models.note import Note
from app.models.opportunity_link import OpportunityLink
from app.models.opportunity_link_digest import (
    OpportunityLinkDigestConfig,
    OpportunityLinkDigestSend,
)
from app.models.role_capability import RoleCapability
from app.models.service_incident import ServiceIncident
from app.models.survey_campaign import (
    SurveyCampaign,
    SurveyCampaignGroup,
    SurveyCampaignGroupMember,
)
from app.models.survey_email_event import SurveyEmailEvent
from app.models.survey_email_message import SurveyEmailMessage
from app.models.survey_one_off import SurveyOneOff, SurveyOneOffSendLog
from app.models.survey_reset import SurveyResetLog
from app.models.survey_response import SurveyResponse
from app.models.survey_retirement import SurveyCampaignRetirement
from app.models.survey_schedule import SurveySchedule, SurveySendLog
from app.models.survey_send_config import SurveySendConfig
from app.models.tags import AlumniStatusLabel, AlumniTag, StatusLabel, Tag
from app.models.user import Role, User, UserRole
from app.models.vocabulary import VocabularyTerm

__all__ = [
    "AlertDeliveryConfig",
    "AlertMessageTemplate",
    "Alumni",
    "AlumniContactInfo",
    "AlumniEngagement",
    "AlumniProgramEngagement",
    "AlumniStatusLabel",
    "AlumniTag",
    "Attachment",
    "AuditLog",
    "CurrentEmployment",
    "CustomEngagement",
    "DataSource",
    "Donation",
    "DuplicateCandidate",
    "EducationHistory",
    "EmploymentHistory",
    "EngineerActionLog",
    "Event",
    "EventAttendance",
    "FinanceSocietyLeadership",
    "FollowUpTask",
    "Interaction",
    "LoginAttempt",
    "LoginEvent",
    "LoginFailure",
    "LoginIpBlock",
    "MaintenanceMode",
    "NewPeopleInvite",
    "NewPeopleSurveyLink",
    "NewPersonSubmission",
    "Note",
    "OpportunityLink",
    "OpportunityLinkDigestConfig",
    "OpportunityLinkDigestSend",
    "Role",
    "RoleCapability",
    "ServiceIncident",
    "StatusLabel",
    "Survey",
    "SurveyCampaignRetirement",
    "SurveyCampaign",
    "SurveyCampaignGroup",
    "SurveyCampaignGroupMember",
    "SurveyEmailEvent",
    "SurveyEmailMessage",
    "SurveyOneOff",
    "SurveyOneOffSendLog",
    "SurveyResetLog",
    "SurveyResponse",
    "SurveySchedule",
    "SurveySendConfig",
    "SurveySendLog",
    "Tag",
    "User",
    "UserRole",
    "VocabularyTerm",
]
