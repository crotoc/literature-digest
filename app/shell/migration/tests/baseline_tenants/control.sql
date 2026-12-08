CREATE TABLE account_sessions (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);
CREATE TABLE accounts (
	id INTEGER NOT NULL, 
	username VARCHAR(64) NOT NULL, 
	email VARCHAR(255) NOT NULL, 
	password_hash VARCHAR(255) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE api_tokens (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	name VARCHAR(100), 
	lookup_prefix VARCHAR(12) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	last_used_at DATETIME, 
	revoked_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);
CREATE TABLE libraries (
	id INTEGER NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE library_members (
	id INTEGER NOT NULL, 
	library_id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_library_member UNIQUE (library_id, account_id), 
	FOREIGN KEY(library_id) REFERENCES libraries (id)
);
CREATE TABLE password_resets (
	id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	lookup_prefix VARCHAR(12) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);
CREATE TABLE settings_site (
	id INTEGER NOT NULL, 
	module VARCHAR(64) NOT NULL, 
	"key" VARCHAR(128) NOT NULL, 
	value_json JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (module, "key")
);
CREATE TABLE share_works (
	id INTEGER NOT NULL, 
	share_id INTEGER NOT NULL, 
	work_id INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_share_work UNIQUE (share_id, work_id), 
	FOREIGN KEY(share_id) REFERENCES shares (id)
);
CREATE TABLE shares (
	id INTEGER NOT NULL, 
	library_id INTEGER NOT NULL, 
	account_id INTEGER NOT NULL, 
	token_prefix VARCHAR(32) NOT NULL, 
	token_hash VARCHAR(128) NOT NULL, 
	include_files BOOLEAN DEFAULT '1' NOT NULL, 
	include_notes BOOLEAN DEFAULT '0' NOT NULL, 
	created_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE INDEX ix_account_sessions_account_id ON account_sessions (account_id);
CREATE UNIQUE INDEX ix_accounts_email ON accounts (email);
CREATE UNIQUE INDEX ix_accounts_username ON accounts (username);
CREATE INDEX ix_api_tokens_account_id ON api_tokens (account_id);
CREATE INDEX ix_api_tokens_lookup_prefix ON api_tokens (lookup_prefix);
CREATE INDEX ix_library_members_account_id ON library_members (account_id);
CREATE INDEX ix_library_members_library_id ON library_members (library_id);
CREATE INDEX ix_password_resets_account_id ON password_resets (account_id);
CREATE INDEX ix_password_resets_lookup_prefix ON password_resets (lookup_prefix);
CREATE INDEX ix_settings_site_module ON settings_site (module);
CREATE INDEX ix_share_works_share_id ON share_works (share_id);
CREATE INDEX ix_share_works_work_id ON share_works (work_id);
CREATE INDEX ix_shares_account_id ON shares (account_id);
CREATE INDEX ix_shares_library_id ON shares (library_id);
CREATE INDEX ix_shares_token_prefix ON shares (token_prefix);
