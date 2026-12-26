-- Before and after ailab-old-accounts-remove.ops: who may do what on cchifor/ailab. Read-only; run it in a read-only transaction.
-- 1. `collaborator` lines: every direct collaborator of today with its mode (1 read, 2 write, 3 admin). Before the operation,
--    the accounts of the AgentForge time with mode 2 or more must be exactly the nine names of the ops file.
-- 2. `account` lines: always the same nine, so that an account whose entry was deleted still prints a line. Afterwards each has
--    entry 0, team_code 0 and team_pulls 0.
--    entry = the direct collaborator mode (0 = none); team_code and team_pulls = the highest team_unit mode for the code (1)
--    and pull-request (3) units over the organization's teams that cover this repository (owners team = 4).
--    A token counts as used only when it was updated after its creation.
select 'collaborator', u.lower_name, concat('mode ', c.mode)
from collaboration c join repository r on r.id = c.repo_id join "user" o on o.id = r.owner_id join "user" u on u.id = c.user_id
where o.lower_name = 'cchifor' and r.lower_name = 'ailab' order by u.lower_name;
with r as (select r.id, r.owner_id from repository r join "user" o on o.id = r.owner_id
           where o.lower_name = 'cchifor' and r.lower_name = 'ailab'),
n(login) as (values ('conductor-bot'), ('af-reviewer'), ('agentforge-bootstrap-bot'), ('agentforge-reviewer-bot'), ('impl-bot'),
  ('ops-bot'), ('planner-bot'), ('reviewer-bot'), ('tester-bot')),
tm as (select tu.uid, t.id as team_id, (t.lower_name = 'owners') as is_owner
       from team_user tu join team t on t.id = tu.team_id, r
       where tu.org_id = r.owner_id and (t.includes_all_repositories or exists (
         select 1 from team_repo tr where tr.team_id = t.id and tr.repo_id = r.id)))
select 'account', n.login, case when u.id is null then 'NO SUCH ACCOUNT' else concat('id ', u.id,
  ', entry ', coalesce((select c.mode from collaboration c, r where c.repo_id = r.id and c.user_id = u.id), 0),
  ', team_code ', coalesce((select max(case when tm.is_owner then 4 else x.access_mode end) from tm
      left join team_unit x on x.team_id = tm.team_id and x.type = 1 where tm.uid = u.id), 0),
  ', team_pulls ', coalesce((select max(case when tm.is_owner then 4 else x.access_mode end) from tm
      left join team_unit x on x.team_id = tm.team_id and x.type = 3 where tm.uid = u.id), 0),
  ', site_admin ', u.is_admin, ', active ', u.is_active, ', prohibit_login ', u.prohibit_login,
  ', tokens ', (select count(*) from access_token k where k.uid = u.id),
  ', token_last_used ', coalesce((select to_char(to_timestamp(max(k.updated_unix)), 'YYYY-MM-DD') from access_token k
      where k.uid = u.id and k.updated_unix > k.created_unix), 'never'),
  ', status_last ', coalesce((select to_char(to_timestamp(max(cs.created_unix)), 'YYYY-MM-DD') from commit_status cs, r
      where cs.creator_id = u.id and cs.repo_id = r.id), 'never')) end
from n left join "user" u on u.lower_name = n.login order by n.login;
