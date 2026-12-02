"""Past survey campaigns + engineer campaign groups (api#714).

* ``GET /survey/campaign-history`` — every campaign, live and past, numbers
  only. On the read-only progress gate (``surveys.progress``, which
  ``surveys.manage`` also satisfies) because the Survey tab's Progress view
  shows it, students included. It names nobody.
* ``GET /survey/campaign-groups/progress`` — every group as a copy of the
  Campaign Progress table (the Survey tab's group boxes). Same progress gate,
  students included; numbers only, names nobody.
* ``GET /survey/campaign-rounds/progress`` — previous campaigns "pushed down"
  under the Progress table, one box per round (campaigns whose cycle ended the
  same day). Same progress gate, students included; numbers only.
* Everything that WRITES — renaming a campaign, and every other group route —
  is engineer-only (``RequireEngineer``), enforced here, not in the UI. The
  engineer console's own group list (``GET /survey/campaign-groups``) stays
  engineer-only too.

Engineer writes audit through ``AuditLog``; the ``before_flush`` hook moves an
engineer's rows into ``engineer_action_log``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import RequireEngineer, RequireSurveysProgress
from app.core.database import get_session
from app.schemas.survey_campaign import (
    SurveyCampaignGroupAddRequest,
    SurveyCampaignGroupItem,
    SurveyCampaignGroupNameRequest,
    SurveyCampaignGroupProgress,
    SurveyCampaignHistoryItem,
    SurveyCampaignLabelUpdate,
    SurveyCampaignRoundProgress,
)
from app.services import survey_campaign_history

router = APIRouter(prefix="/survey", tags=["survey"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
_Id = Annotated[int, Path(ge=1, le=2**62)]


@router.get("/campaign-history", response_model=list[SurveyCampaignHistoryItem])
async def list_campaign_history(
    user: RequireSurveysProgress, session: SessionDep
) -> list[SurveyCampaignHistoryItem]:
    """Every survey campaign, newest graduation year and newest cycle first.

    ``live`` campaigns (each year's current cycle) are computed on this read with
    the Progress table's rules; past ones were frozen when their cycle ended."""
    return await survey_campaign_history.list_history(session)


@router.patch("/campaign-history/{campaign_id}", response_model=SurveyCampaignHistoryItem)
async def update_campaign_label(
    campaign_id: _Id,
    body: SurveyCampaignLabelUpdate,
    user: RequireEngineer,
    session: SessionDep,
) -> SurveyCampaignHistoryItem:
    """Rename a campaign (engineer only). An empty label restores the default."""
    return await survey_campaign_history.set_label(
        session, campaign_id, body.label, actor_user_id=user.user_id
    )


@router.get("/campaign-groups", response_model=list[SurveyCampaignGroupItem])
async def list_campaign_groups(
    user: RequireEngineer, session: SessionDep
) -> list[SurveyCampaignGroupItem]:
    """Every campaign group with its campaigns and totals (engineer only)."""
    return await survey_campaign_history.list_groups(session)


@router.get("/campaign-groups/progress", response_model=list[SurveyCampaignGroupProgress])
async def list_campaign_group_progress(
    user: RequireSurveysProgress, session: SessionDep
) -> list[SurveyCampaignGroupProgress]:
    """Every campaign group, newest first, each as a Campaign Progress table:
    one row per campaign plus an "All years" total (read-only; progress viewers,
    students included). Live campaigns are computed with the Progress table's
    own code; past ones are as saved when their cycle ended."""
    return await survey_campaign_history.list_group_progress(session)


@router.get("/campaign-rounds/progress", response_model=list[SurveyCampaignRoundProgress])
async def list_campaign_round_progress(
    user: RequireSurveysProgress, session: SessionDep
) -> list[SurveyCampaignRoundProgress]:
    """Previous campaigns, one round per day a cycle ended (newest first), each
    as a Campaign Progress table: one row per year plus an "All years" total
    (read-only; progress viewers, students included). Rows are as saved when
    their cycle ended; columns a pre-full-freeze row lacked are filled in once,
    as of that freeze, by the Progress table's own code."""
    return await survey_campaign_history.list_round_progress(session)


@router.post("/campaign-groups", response_model=SurveyCampaignGroupItem, status_code=201)
async def create_campaign_group(
    body: SurveyCampaignGroupNameRequest, user: RequireEngineer, session: SessionDep
) -> SurveyCampaignGroupItem:
    return await survey_campaign_history.create_group(
        session, body.name, actor_user_id=user.user_id
    )


@router.patch("/campaign-groups/{group_id}", response_model=SurveyCampaignGroupItem)
async def rename_campaign_group(
    group_id: _Id,
    body: SurveyCampaignGroupNameRequest,
    user: RequireEngineer,
    session: SessionDep,
) -> SurveyCampaignGroupItem:
    return await survey_campaign_history.rename_group(
        session, group_id, body.name, actor_user_id=user.user_id
    )


@router.delete("/campaign-groups/{group_id}", status_code=204)
async def delete_campaign_group(
    group_id: _Id, user: RequireEngineer, session: SessionDep
) -> Response:
    """Delete a group. The campaigns in it are not touched."""
    await survey_campaign_history.delete_group(session, group_id, actor_user_id=user.user_id)
    return Response(status_code=204)


@router.post("/campaign-groups/{group_id}/campaigns", response_model=SurveyCampaignGroupItem)
async def add_campaign_to_group(
    group_id: _Id,
    body: SurveyCampaignGroupAddRequest,
    user: RequireEngineer,
    session: SessionDep,
) -> SurveyCampaignGroupItem:
    return await survey_campaign_history.add_to_group(
        session, group_id, body.survey_campaign_id, actor_user_id=user.user_id
    )


@router.delete(
    "/campaign-groups/{group_id}/campaigns/{campaign_id}",
    response_model=SurveyCampaignGroupItem,
)
async def remove_campaign_from_group(
    group_id: _Id,
    campaign_id: _Id,
    user: RequireEngineer,
    session: SessionDep,
) -> SurveyCampaignGroupItem:
    return await survey_campaign_history.remove_from_group(
        session, group_id, campaign_id, actor_user_id=user.user_id
    )
