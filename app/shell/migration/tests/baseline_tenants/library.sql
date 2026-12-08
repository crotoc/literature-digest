CREATE TABLE ai_review_sections (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	template_id INTEGER, 
	heading VARCHAR(200) NOT NULL, 
	body TEXT DEFAULT '' NOT NULL, 
	edited BOOLEAN DEFAULT '0' NOT NULL, 
	model VARCHAR(160), 
	sort_order INTEGER DEFAULT '0' NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	CONSTRAINT uq_ai_review_section UNIQUE (work_id, template_id), 
	FOREIGN KEY(template_id) REFERENCES ai_review_templates (id)
);
CREATE TABLE attachments (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	filename VARCHAR(512) NOT NULL, 
	original_filename VARCHAR(512) DEFAULT '' NOT NULL, 
	rel_path VARCHAR(1024), 
	digest VARCHAR(64) NOT NULL, 
	size INTEGER NOT NULL, 
	content_type VARCHAR(128), 
	created_at DATETIME NOT NULL
);
CREATE TABLE chat_messages (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	thread_id INTEGER NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	content TEXT NOT NULL, 
	citations JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	FOREIGN KEY(thread_id) REFERENCES chat_threads (id)
);
CREATE TABLE chat_threads (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	work_id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	title VARCHAR(80), 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL
);
CREATE TABLE duplicate_candidates (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	candidate_work_id INTEGER NOT NULL, 
	reason VARCHAR(32) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	created_at DATETIME NOT NULL, 
	resolved_at DATETIME, 
	CONSTRAINT uq_duplicate_candidate_pair UNIQUE (work_id, candidate_work_id), 
	FOREIGN KEY(work_id) REFERENCES works (id), 
	FOREIGN KEY(candidate_work_id) REFERENCES works (id)
);
CREATE TABLE folders (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	parent_folder_id INTEGER, 
	name VARCHAR(200) NOT NULL, 
	created_at DATETIME NOT NULL, 
	FOREIGN KEY(parent_folder_id) REFERENCES folders (id)
);
CREATE TABLE pdf_chunks (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	work_id INTEGER NOT NULL, 
	page INTEGER NOT NULL, 
	char_start INTEGER NOT NULL, 
	char_end INTEGER NOT NULL, 
	hash VARCHAR(64) NOT NULL, 
	text TEXT NOT NULL, 
	section VARCHAR(32), 
	created_at DATETIME NOT NULL
);
CREATE VIRTUAL TABLE pdf_chunks_fts USING fts5(text, content='pdf_chunks', content_rowid='id');
CREATE TABLE tag_group_members (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	tag_id INTEGER NOT NULL, 
	group_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	CONSTRAINT uq_tag_group_member UNIQUE (tag_id, group_id), 
	FOREIGN KEY(tag_id) REFERENCES tags (id), 
	FOREIGN KEY(group_id) REFERENCES tag_groups (id)
);
CREATE TABLE tag_groups (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	sort_order INTEGER NOT NULL, 
	enabled BOOLEAN DEFAULT '1' NOT NULL, 
	created_at DATETIME NOT NULL, 
	CONSTRAINT uq_tag_group_library_name UNIQUE (library_id, name)
);
CREATE TABLE tags (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	sort_order INTEGER NOT NULL, 
	color VARCHAR(32) DEFAULT '' NOT NULL, 
	enabled BOOLEAN DEFAULT '1' NOT NULL, 
	created_at DATETIME NOT NULL, 
	CONSTRAINT uq_tag_library_name UNIQUE (library_id, name)
);
CREATE TABLE work_folders (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	folder_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	CONSTRAINT uq_work_folder UNIQUE (work_id, folder_id), 
	FOREIGN KEY(folder_id) REFERENCES folders (id)
);
CREATE TABLE work_identifiers (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	scheme VARCHAR(16) NOT NULL, 
	value VARCHAR(512) NOT NULL, 
	value_norm VARCHAR(512) NOT NULL, 
	created_at DATETIME NOT NULL, 
	CONSTRAINT uq_work_identifier UNIQUE (library_id, scheme, value_norm), 
	FOREIGN KEY(work_id) REFERENCES works (id)
);
CREATE TABLE work_notes (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	content TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	CONSTRAINT uq_work_note_work_id UNIQUE (work_id)
);
CREATE TABLE work_provenance (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	work_id INTEGER NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	source_id VARCHAR(128), 
	payload_json JSON, 
	fetched_at DATETIME NOT NULL, 
	FOREIGN KEY(work_id) REFERENCES works (id)
);
CREATE TABLE work_relations (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	from_work_id INTEGER NOT NULL, 
	to_work_id INTEGER NOT NULL, 
	relation_type VARCHAR(32) NOT NULL, 
	created_at DATETIME NOT NULL, 
	CONSTRAINT uq_work_relation UNIQUE (from_work_id, to_work_id, relation_type), 
	FOREIGN KEY(from_work_id) REFERENCES works (id), 
	FOREIGN KEY(to_work_id) REFERENCES works (id)
);
CREATE TABLE work_tags (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	tag_id INTEGER NOT NULL, 
	origin VARCHAR(16) DEFAULT 'manual' NOT NULL, 
	created_at DATETIME NOT NULL, 
	CONSTRAINT uq_work_tag UNIQUE (work_id, tag_id), 
	FOREIGN KEY(tag_id) REFERENCES tags (id)
);
CREATE TABLE works (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	library_id INTEGER NOT NULL, 
	item_type VARCHAR(32) NOT NULL, 
	title TEXT, 
	authors_json JSON NOT NULL, 
	first_author_sort VARCHAR(200) DEFAULT '' NOT NULL, 
	authors_text TEXT DEFAULT '' NOT NULL, 
	year INTEGER, 
	month INTEGER, 
	day INTEGER, 
	container_title TEXT, 
	container_title_full TEXT, 
	volume VARCHAR(64), 
	issue VARCHAR(64), 
	pages VARCHAR(64), 
	publisher TEXT, 
	abstract TEXT, 
	language VARCHAR(32), 
	note TEXT, 
	accessed_date VARCHAR(32), 
	starred BOOLEAN DEFAULT '0' NOT NULL, 
	title_year_key VARCHAR(300), 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	deleted_at DATETIME
);
CREATE INDEX ix_ai_review_sections_library_id ON ai_review_sections (library_id);
CREATE INDEX ix_ai_review_sections_template_id ON ai_review_sections (template_id);
CREATE INDEX ix_ai_review_sections_work_id ON ai_review_sections (work_id);
CREATE INDEX ix_attachments_digest ON attachments (digest);
CREATE INDEX ix_attachments_library_id ON attachments (library_id);
CREATE INDEX ix_attachments_work_id ON attachments (work_id);
CREATE INDEX ix_chat_messages_thread_id ON chat_messages (thread_id);
CREATE INDEX ix_chat_threads_account_id ON chat_threads (account_id);
CREATE INDEX ix_chat_threads_work_id ON chat_threads (work_id);
CREATE INDEX ix_duplicate_candidates_candidate_work_id ON duplicate_candidates (candidate_work_id);
CREATE INDEX ix_duplicate_candidates_library_id ON duplicate_candidates (library_id);
CREATE INDEX ix_duplicate_candidates_work_id ON duplicate_candidates (work_id);
CREATE INDEX ix_folders_library_id ON folders (library_id);
CREATE INDEX ix_folders_parent_folder_id ON folders (parent_folder_id);
CREATE INDEX ix_pdf_chunks_section ON pdf_chunks (section);
CREATE INDEX ix_pdf_chunks_work_id ON pdf_chunks (work_id);
CREATE INDEX ix_tag_group_members_group_id ON tag_group_members (group_id);
CREATE INDEX ix_tag_group_members_tag_id ON tag_group_members (tag_id);
CREATE INDEX ix_tag_groups_library_id ON tag_groups (library_id);
CREATE INDEX ix_tags_library_id ON tags (library_id);
CREATE INDEX ix_work_folders_folder_id ON work_folders (folder_id);
CREATE INDEX ix_work_folders_library_id ON work_folders (library_id);
CREATE INDEX ix_work_folders_work_id ON work_folders (work_id);
CREATE INDEX ix_work_identifiers_library_id ON work_identifiers (library_id);
CREATE INDEX ix_work_identifiers_work_id ON work_identifiers (work_id);
CREATE INDEX ix_work_notes_library_id ON work_notes (library_id);
CREATE INDEX ix_work_notes_work_id ON work_notes (work_id);
CREATE INDEX ix_work_provenance_work_id ON work_provenance (work_id);
CREATE INDEX ix_work_relations_from_work_id ON work_relations (from_work_id);
CREATE INDEX ix_work_relations_library_id ON work_relations (library_id);
CREATE INDEX ix_work_relations_to_work_id ON work_relations (to_work_id);
CREATE INDEX ix_work_tags_library_id ON work_tags (library_id);
CREATE INDEX ix_work_tags_tag_id ON work_tags (tag_id);
CREATE INDEX ix_work_tags_work_id ON work_tags (work_id);
CREATE INDEX ix_works_deleted_at ON works (deleted_at);
CREATE INDEX ix_works_first_author_sort ON works (first_author_sort);
CREATE INDEX ix_works_library_id ON works (library_id);
CREATE INDEX ix_works_starred ON works (starred);
CREATE INDEX ix_works_title_year_key ON works (title_year_key);
CREATE TRIGGER pdf_chunks_ad AFTER DELETE ON pdf_chunks BEGIN
    INSERT INTO pdf_chunks_fts(pdf_chunks_fts, rowid, text) VALUES('delete', old.id, old.text);
END;
CREATE TRIGGER pdf_chunks_ai AFTER INSERT ON pdf_chunks BEGIN
    INSERT INTO pdf_chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER pdf_chunks_au AFTER UPDATE ON pdf_chunks BEGIN
    INSERT INTO pdf_chunks_fts(pdf_chunks_fts, rowid, text) VALUES('delete', old.id, old.text);
    INSERT INTO pdf_chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
