CREATE TABLE ai_control_messages (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	room_id INTEGER, 
	direction VARCHAR(3) NOT NULL, 
	kind VARCHAR(8) NOT NULL, 
	body TEXT NOT NULL, 
	buttons TEXT, 
	buttons_used BOOLEAN NOT NULL, 
	handled BOOLEAN NOT NULL, 
	origin VARCHAR(8) NOT NULL, 
	tg_sent BOOLEAN NOT NULL, 
	tg_message_id INTEGER, 
	tg_attempts INTEGER NOT NULL, 
	tg_buttons_cleared BOOLEAN NOT NULL, 
	ref_id INTEGER, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(room_id) REFERENCES ai_control_rooms (id)
);
CREATE TABLE ai_control_rooms (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	status VARCHAR(8) NOT NULL, 
	telegram_state VARCHAR(8) NOT NULL, 
	telegram_thread_id INTEGER, 
	telegram_destination_id INTEGER, 
	chat_thread_id INTEGER, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE ai_control_segments (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	first_message_id INTEGER NOT NULL, 
	last_message_id INTEGER NOT NULL, 
	started_at DATETIME NOT NULL, 
	ended_at DATETIME NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	summary TEXT NOT NULL, 
	tags TEXT NOT NULL, 
	work_ids TEXT NOT NULL, 
	described BOOLEAN NOT NULL, 
	describe_attempts INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_ai_control_segment_start UNIQUE (account_id, first_message_id)
);
CREATE TABLE ai_review_templates (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	description TEXT DEFAULT '' NOT NULL, 
	instruction_from_description TEXT DEFAULT '' NOT NULL, 
	instruction TEXT NOT NULL, 
	enabled BOOLEAN DEFAULT '1' NOT NULL, 
	sort_order INTEGER DEFAULT '0' NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_ai_review_template_name UNIQUE (account_id, name)
);
CREATE TABLE ai_tag_templates (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	description TEXT DEFAULT '' NOT NULL, 
	instruction_from_description TEXT DEFAULT '' NOT NULL, 
	instruction TEXT NOT NULL, 
	enabled BOOLEAN DEFAULT '1' NOT NULL, 
	sort_order INTEGER DEFAULT '0' NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_ai_tag_template_name UNIQUE (account_id, name)
);
CREATE TABLE backup_records (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	filename VARCHAR(200) NOT NULL, 
	size_bytes INTEGER NOT NULL, 
	storage VARCHAR(16) NOT NULL, 
	location VARCHAR(500) NOT NULL, 
	storage_ref INTEGER, 
	tiers VARCHAR(64) NOT NULL, 
	include_secrets BOOLEAN NOT NULL, 
	summary_json JSON NOT NULL, 
	passphrase_ciphertext TEXT, 
	passphrase_viewed_at DATETIME, 
	reveal_failures INTEGER NOT NULL, 
	reveal_locked_until DATETIME, 
	download_count INTEGER NOT NULL, 
	last_downloaded_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE candidates (
	id INTEGER NOT NULL, 
	discovery_run_id INTEGER NOT NULL, 
	intent_id INTEGER NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	source_id VARCHAR(128) NOT NULL, 
	title TEXT, 
	url TEXT, 
	payload_json JSON, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_candidate_source UNIQUE (intent_id, source, source_id), 
	FOREIGN KEY(discovery_run_id) REFERENCES discovery_runs (id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id)
);
CREATE TABLE connections (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	is_default BOOLEAN NOT NULL, 
	config_json JSON NOT NULL, 
	secret_ciphertext TEXT, 
	last_checked_at DATETIME, 
	last_check_ok BOOLEAN, 
	last_check_message TEXT, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE discovery_runs (
	id INTEGER NOT NULL, 
	intent_id INTEGER NOT NULL, 
	intent_version_id INTEGER NOT NULL, 
	job_id INTEGER NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	candidate_count INTEGER NOT NULL, 
	new_candidate_count INTEGER NOT NULL, 
	error TEXT, 
	started_at DATETIME NOT NULL, 
	finished_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id), 
	FOREIGN KEY(intent_version_id) REFERENCES intent_versions (id)
);
CREATE TABLE intent_destinations (
	id INTEGER NOT NULL, 
	intent_id INTEGER NOT NULL, 
	destination_id INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (intent_id, destination_id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id)
);
CREATE TABLE intent_seen (
	id INTEGER NOT NULL, 
	intent_id INTEGER NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	source_id VARCHAR(128) NOT NULL, 
	outcome VARCHAR(16), 
	first_seen_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_intent_seen_source UNIQUE (intent_id, source, source_id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id)
);
CREATE TABLE intent_versions (
	id INTEGER NOT NULL, 
	intent_id INTEGER NOT NULL, 
	query_json JSON NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	model VARCHAR(160), 
	status VARCHAR(16) NOT NULL, 
	error TEXT, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(intent_id) REFERENCES intents (id)
);
CREATE TABLE intents (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	question_text TEXT NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	candidate_limit INTEGER NOT NULL, 
	lookback_days INTEGER NOT NULL, 
	query_override TEXT, 
	search_kinds VARCHAR(64) NOT NULL, 
	telegram_thread_id INTEGER, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE jobs (
	id INTEGER NOT NULL, 
	parent_job_id INTEGER, 
	account_id INTEGER NOT NULL, 
	library_id INTEGER, 
	kind VARCHAR(64) NOT NULL, 
	status VARCHAR(32) NOT NULL, 
	reason VARCHAR(64), 
	counts_json JSON NOT NULL, 
	cursor TEXT, 
	payload_json JSON NOT NULL, 
	worker_id VARCHAR(64), 
	leased_until DATETIME, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	started_at DATETIME, 
	finished_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(parent_job_id) REFERENCES jobs (id)
);
CREATE TABLE naming_templates (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	pattern TEXT NOT NULL, 
	is_active BOOLEAN DEFAULT '0' NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_naming_template_name UNIQUE (account_id, name)
);
CREATE TABLE rooms (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	owner_kind VARCHAR(16) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	destination_id INTEGER NOT NULL, 
	room_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (owner_kind, owner_id, destination_id)
);
CREATE TABLE schedules (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	target_kind VARCHAR(64) NOT NULL, 
	target_id INTEGER NOT NULL, 
	cron VARCHAR(64) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	last_run_at DATETIME, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_schedule_target UNIQUE (target_kind, target_id)
);
CREATE TABLE settings_account (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	module VARCHAR(64) NOT NULL, 
	"key" VARCHAR(128) NOT NULL, 
	value_json JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (account_id, module, "key")
);
CREATE TABLE trace_steps (
	id INTEGER NOT NULL, 
	trace_id INTEGER NOT NULL, 
	step_type VARCHAR(64) NOT NULL, 
	action VARCHAR(256), 
	observation JSON NOT NULL, 
	error_message TEXT, 
	recovery_suggestion TEXT, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(trace_id) REFERENCES traces (id)
);
CREATE TABLE traces (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	job_id INTEGER NOT NULL, 
	source_url VARCHAR(2048) NOT NULL, 
	final_status VARCHAR(32) NOT NULL, 
	final_reason VARCHAR(256), 
	created_at DATETIME NOT NULL, 
	completed_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE usage_counters (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	period VARCHAR(32) NOT NULL, 
	kind VARCHAR(64) NOT NULL, 
	count BIGINT NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (account_id, period, kind)
);
CREATE INDEX ix_ai_control_messages_account_id ON ai_control_messages (account_id);
CREATE INDEX ix_ai_control_messages_room_id ON ai_control_messages (room_id);
CREATE INDEX ix_ai_control_rooms_account_id ON ai_control_rooms (account_id);
CREATE INDEX ix_ai_control_segments_account_id ON ai_control_segments (account_id);
CREATE INDEX ix_ai_review_templates_account_id ON ai_review_templates (account_id);
CREATE INDEX ix_ai_tag_templates_account_id ON ai_tag_templates (account_id);
CREATE INDEX ix_backup_records_account_id ON backup_records (account_id);
CREATE INDEX ix_candidates_discovery_run_id ON candidates (discovery_run_id);
CREATE INDEX ix_candidates_intent_id ON candidates (intent_id);
CREATE INDEX ix_connections_account_id ON connections (account_id);
CREATE INDEX ix_connections_kind ON connections (kind);
CREATE INDEX ix_discovery_runs_intent_id ON discovery_runs (intent_id);
CREATE INDEX ix_discovery_runs_job_id ON discovery_runs (job_id);
CREATE INDEX ix_intent_destinations_destination_id ON intent_destinations (destination_id);
CREATE INDEX ix_intent_destinations_intent_id ON intent_destinations (intent_id);
CREATE INDEX ix_intent_seen_intent_id ON intent_seen (intent_id);
CREATE INDEX ix_intent_versions_intent_id ON intent_versions (intent_id);
CREATE INDEX ix_intents_account_id ON intents (account_id);
CREATE INDEX ix_jobs_account_id ON jobs (account_id);
CREATE INDEX ix_jobs_kind ON jobs (kind);
CREATE INDEX ix_jobs_library_id ON jobs (library_id);
CREATE INDEX ix_jobs_parent_job_id ON jobs (parent_job_id);
CREATE INDEX ix_jobs_status ON jobs (status);
CREATE INDEX ix_naming_templates_account_id ON naming_templates (account_id);
CREATE INDEX ix_rooms_account_id ON rooms (account_id);
CREATE INDEX ix_rooms_destination_id ON rooms (destination_id);
CREATE INDEX ix_schedules_account_id ON schedules (account_id);
CREATE INDEX ix_schedules_target_id ON schedules (target_id);
CREATE INDEX ix_schedules_target_kind ON schedules (target_kind);
CREATE INDEX ix_settings_account_account_id ON settings_account (account_id);
CREATE INDEX ix_settings_account_module ON settings_account (module);
CREATE INDEX ix_trace_steps_trace_id ON trace_steps (trace_id);
CREATE INDEX ix_traces_account_id ON traces (account_id);
CREATE INDEX ix_traces_job_id ON traces (job_id);
CREATE INDEX ix_traces_library_id ON traces (library_id);
CREATE INDEX ix_traces_work_id ON traces (work_id);
CREATE INDEX ix_usage_counters_account_id ON usage_counters (account_id);
CREATE INDEX ix_usage_counters_kind ON usage_counters (kind);
CREATE INDEX ix_usage_counters_period ON usage_counters (period);
