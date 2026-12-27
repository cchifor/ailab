-- Before and after dsh-collaborator-remove.ops: where dsh has access. Read-only; run it in a read-only transaction.
-- `entry` lines: every repository with dsh as a direct collaborator, with its mode (1 read, 2 write, 3 admin). Before, exactly:
--    cchifor/ailab 2, cchifor/cloudlab 1, cchifor/dsh-team-conductor 3, cchifor/llm-router 2, cchifor/platform 1.
--    Another repository or another mode is a reason to stop. Afterwards there is no `entry` line.
-- `account` line: always one, so that "no entry" cannot come from another database or another name. Before: entries 5, teams 0.
--    Afterwards entries 0, teams 0, access 0. NO SUCH ACCOUNT proves nothing.
--    access = the rows of Gitea's own table `access`, for repositories of others: a second proof beside the entries.
--    own_repositories = repositories that belong to dsh itself; the operation does not touch them.
--    approvals_open = its approvals on open pull requests that still count. The operation does not touch them either:
--    somebody must dismiss any that is left by hand.
select 'entry', concat(o.lower_name, '/', r.lower_name), concat('mode ', c.mode)
from collaboration c join "user" u on u.id = c.user_id join repository r on r.id = c.repo_id join "user" o on o.id = r.owner_id
where u.lower_name = 'dsh' order by 2;
with n(login) as (values ('dsh'))
select 'account', n.login, case when u.id is null then 'NO SUCH ACCOUNT: this proves nothing' else concat('id ', u.id,
  ', entries ', (select count(*) from collaboration c where c.user_id = u.id),
  ', teams ', (select count(*) from team_user t where t.uid = u.id),
  ', access ', (select count(*) from access a join repository r on r.id = a.repo_id where a.user_id = u.id and r.owner_id <> u.id),
  ', own_repositories ', (select count(*) from repository r where r.owner_id = u.id),
  ', approvals_open ', (select count(*) from review v join issue i on i.id = v.issue_id
      where v.reviewer_id = u.id and v.type = 1 and v.official and not v.dismissed and i.is_pull and not i.is_closed),
  ', site_admin ', u.is_admin) end
from n left join "user" u on u.lower_name = n.login;
