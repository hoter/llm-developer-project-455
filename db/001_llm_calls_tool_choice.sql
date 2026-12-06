-- Что модель хода видела при последнем вызове: диалог с инструментами
-- или JSON-вердикт (guided-план без tools). Нужно, чтобы отчёт батареи
-- отличал «агент не захотел инструмент» от «инструменты не показывали».
alter table llm_calls add column if not exists tool_choice text not null default '';
