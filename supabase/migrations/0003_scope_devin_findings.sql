-- Devin findings are keyed per PR, so a record for one PR can't overwrite another repo's row.
alter table stationed_review.devin_findings drop constraint if exists devin_findings_comment_id_key;
do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'devin_findings_repo_pr_comment_id_key') then
    alter table stationed_review.devin_findings
      add constraint devin_findings_repo_pr_comment_id_key unique (repo, pr, comment_id);
  end if;
end $$;
