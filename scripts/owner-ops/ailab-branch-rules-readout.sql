-- Every branch-protection rule of cchifor/ailab, one line per column (rule|column|value), then one line for each review bot
-- and each account with admin on the repository (account|login|id and access). Read-only. The API shows both to repository
-- admins only, so they are read here, before and after an owner operation, and the two are diffed. How to run it:
-- docs/runbooks/owner-credentials.md, "The merge rule of cchifor/ailab main".
-- An empty list prints as nothing. The database holds one as NULL, null or [], and Gitea's first write to a rule older than
-- its 1.27 bypass columns turns their NULL into null: without the `case`, the diff would show columns nobody changed.
-- Access is Gitea's own sum of the collaborator entry and the teams: 2 write, 3 admin, 4 owner. A site admin has all of it.
select p.branch_name, e.key, case when e.value in ('null', '[]') then '' else e.value end
from protected_branch p join repository r on r.id = p.repo_id join "user" u on u.id = r.owner_id
cross join lateral json_each_text(row_to_json(p)) e
where u.lower_name = 'cchifor' and r.lower_name = 'ailab' order by p.id, e.key;
select 'account', u.lower_name, concat('id ', u.id, ', access ', coalesce(a.mode, 0), case when u.is_admin then ', site admin' end)
from "user" u left join access a on a.user_id = u.id and a.repo_id = (select r.id from repository r
join "user" o on o.id = r.owner_id where o.lower_name = 'cchifor' and r.lower_name = 'ailab')
where u.lower_name in ('reviewer-claude', 'reviewer-codex') or a.mode >= 3 or u.is_admin order by u.lower_name;
