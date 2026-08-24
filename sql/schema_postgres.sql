-- IPH TM Billing / Flo Connect schema, generated from SQLAlchemy models
CREATE TABLE IF NOT EXISTS class_aliases (
	id SERIAL NOT NULL, 
	from_name VARCHAR(150) NOT NULL, 
	to_class VARCHAR(150) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_class_alias_from UNIQUE (from_name)
);
CREATE INDEX IF NOT EXISTS ix_class_aliases_from_name ON class_aliases (from_name);

CREATE TABLE IF NOT EXISTS rate_sets (
	id SERIAL NOT NULL, 
	name VARCHAR(120) NOT NULL, 
	division VARCHAR(60) NOT NULL, 
	client VARCHAR(120) NOT NULL, 
	basis VARCHAR(60) NOT NULL, 
	labour_hours_per_day FLOAT NOT NULL, 
	equip_hours_per_day FLOAT NOT NULL, 
	pickup_day_rate FLOAT NOT NULL, 
	loa_travel_mode VARCHAR(12) NOT NULL, 
	loa_per_day FLOAT NOT NULL, 
	travel_per_day FLOAT NOT NULL, 
	effective_date DATE, 
	through_date DATE, 
	source_file VARCHAR(255) NOT NULL, 
	is_default BOOLEAN NOT NULL, 
	notes TEXT NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_rate_sets_name ON rate_sets (name);

CREATE TABLE IF NOT EXISTS resource_people (
	id SERIAL NOT NULL, 
	external_id VARCHAR(120) NOT NULL, 
	name VARCHAR(150) NOT NULL, 
	employee_number VARCHAR(50) NOT NULL, 
	job_title VARCHAR(120) NOT NULL, 
	trade_group VARCHAR(120) NOT NULL, 
	status VARCHAR(30) NOT NULL, 
	hours_per_day FLOAT NOT NULL, 
	source VARCHAR(30) NOT NULL, 
	synced_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS ix_resource_people_external_id ON resource_people (external_id);
CREATE INDEX IF NOT EXISTS ix_resource_people_name ON resource_people (name);

CREATE TABLE IF NOT EXISTS equipment_rates (
	id SERIAL NOT NULL, 
	rate_set_id INTEGER NOT NULL, 
	class_name VARCHAR(150) NOT NULL, 
	category VARCHAR(60) NOT NULL, 
	unit VARCHAR(20) NOT NULL, 
	cost_rate FLOAT NOT NULL, 
	bill_rate FLOAT NOT NULL, 
	daily_rate FLOAT NOT NULL, 
	weekly_rate FLOAT NOT NULL, 
	four_week_rate FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(rate_set_id) REFERENCES rate_sets (id)
);
CREATE INDEX IF NOT EXISTS ix_equipment_rates_class_name ON equipment_rates (class_name);
CREATE INDEX IF NOT EXISTS ix_equipment_rates_rate_set_id ON equipment_rates (rate_set_id);

CREATE TABLE IF NOT EXISTS labor_rates (
	id SERIAL NOT NULL, 
	rate_set_id INTEGER NOT NULL, 
	class_name VARCHAR(100) NOT NULL, 
	cost_rate FLOAT NOT NULL, 
	bill_rate FLOAT NOT NULL, 
	ot_rate FLOAT NOT NULL, 
	dt_rate FLOAT NOT NULL, 
	blended_rate FLOAT NOT NULL, 
	effective_date DATE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(rate_set_id) REFERENCES rate_sets (id)
);
CREATE INDEX IF NOT EXISTS ix_labor_rates_class_name ON labor_rates (class_name);
CREATE INDEX IF NOT EXISTS ix_labor_rates_rate_set_id ON labor_rates (rate_set_id);

CREATE TABLE IF NOT EXISTS markup_rules (
	id SERIAL NOT NULL, 
	rate_set_id INTEGER NOT NULL, 
	cost_category VARCHAR(1) NOT NULL, 
	markup_pct FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_markup_set_cat UNIQUE (rate_set_id, cost_category), 
	FOREIGN KEY(rate_set_id) REFERENCES rate_sets (id)
);
CREATE INDEX IF NOT EXISTS ix_markup_rules_rate_set_id ON markup_rules (rate_set_id);

CREATE TABLE IF NOT EXISTS projects (
	id SERIAL NOT NULL, 
	number VARCHAR(50) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	gc VARCHAR(255) NOT NULL, 
	client VARCHAR(255) NOT NULL, 
	procore_project_id VARCHAR(50) NOT NULL, 
	spectrum_job VARCHAR(50) NOT NULL, 
	status VARCHAR(30) NOT NULL, 
	contract_value FLOAT NOT NULL, 
	rate_set_id INTEGER, 
	folder_path VARCHAR(500) NOT NULL, 
	bill_to TEXT NOT NULL, 
	holdback_pct FLOAT NOT NULL, 
	gst_pct FLOAT NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(rate_set_id) REFERENCES rate_sets (id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_projects_number ON projects (number);

CREATE TABLE IF NOT EXISTS assignments (
	id SERIAL NOT NULL, 
	kind VARCHAR(12) NOT NULL, 
	external_id VARCHAR(120) NOT NULL, 
	project_id INTEGER, 
	procore_project_id VARCHAR(50) NOT NULL, 
	project_number VARCHAR(50) NOT NULL, 
	project_name VARCHAR(255) NOT NULL, 
	person_id INTEGER, 
	person_external_id VARCHAR(120) NOT NULL, 
	person_name VARCHAR(150) NOT NULL, 
	job_title VARCHAR(120) NOT NULL, 
	trade_group VARCHAR(120) NOT NULL, 
	status VARCHAR(40) NOT NULL, 
	start_date DATE, 
	end_date DATE, 
	hours_per_day FLOAT NOT NULL, 
	percent_allocation FLOAT NOT NULL, 
	workers INTEGER NOT NULL, 
	work_days VARCHAR(7) NOT NULL, 
	shift_mode VARCHAR(10) NOT NULL, 
	rotation_on INTEGER NOT NULL, 
	rotation_off INTEGER NOT NULL, 
	rotation_anchor DATE, 
	notes TEXT NOT NULL, 
	source VARCHAR(30) NOT NULL, 
	push_state VARCHAR(12) NOT NULL, 
	push_action VARCHAR(10) NOT NULL, 
	push_diff TEXT NOT NULL, 
	push_error TEXT NOT NULL, 
	edited_by VARCHAR(120) NOT NULL, 
	edited_at TIMESTAMP WITHOUT TIME ZONE, 
	synced_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id), 
	FOREIGN KEY(person_id) REFERENCES resource_people (id)
);
CREATE INDEX IF NOT EXISTS ix_assignments_end_date ON assignments (end_date);
CREATE INDEX IF NOT EXISTS ix_assignments_external_id ON assignments (external_id);
CREATE INDEX IF NOT EXISTS ix_assignments_kind ON assignments (kind);
CREATE INDEX IF NOT EXISTS ix_assignments_person_id ON assignments (person_id);
CREATE INDEX IF NOT EXISTS ix_assignments_person_name ON assignments (person_name);
CREATE INDEX IF NOT EXISTS ix_assignments_procore_project_id ON assignments (procore_project_id);
CREATE INDEX IF NOT EXISTS ix_assignments_project_id ON assignments (project_id);
CREATE INDEX IF NOT EXISTS ix_assignments_push_state ON assignments (push_state);
CREATE INDEX IF NOT EXISTS ix_assignments_start_date ON assignments (start_date);
CREATE INDEX IF NOT EXISTS ix_assignments_status ON assignments (status);

CREATE TABLE IF NOT EXISTS client_invoices (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	number VARCHAR(60) NOT NULL, 
	invoice_date DATE, 
	period_start DATE, 
	period_end DATE, 
	status VARCHAR(20) NOT NULL, 
	bill_to TEXT NOT NULL, 
	notes TEXT NOT NULL, 
	ticket_filter VARCHAR(60) NOT NULL, 
	subtotal FLOAT NOT NULL, 
	holdback_pct FLOAT NOT NULL, 
	holdback_amount FLOAT NOT NULL, 
	gst_pct FLOAT NOT NULL, 
	gst_amount FLOAT NOT NULL, 
	total_due FLOAT NOT NULL, 
	posted_to_sov BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_invoice_project_number UNIQUE (project_id, number), 
	FOREIGN KEY(project_id) REFERENCES projects (id)
);
CREATE INDEX IF NOT EXISTS ix_client_invoices_project_id ON client_invoices (project_id);
CREATE INDEX IF NOT EXISTS ix_client_invoices_status ON client_invoices (status);

CREATE TABLE IF NOT EXISTS daily_logs (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	log_date DATE, 
	kind VARCHAR(20) NOT NULL, 
	author VARCHAR(150) NOT NULL, 
	manpower INTEGER NOT NULL, 
	weather VARCHAR(120) NOT NULL, 
	notes TEXT NOT NULL, 
	source VARCHAR(50) NOT NULL, 
	external_id VARCHAR(120) NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id)
);
CREATE INDEX IF NOT EXISTS ix_daily_logs_external_id ON daily_logs (external_id);
CREATE INDEX IF NOT EXISTS ix_daily_logs_log_date ON daily_logs (log_date);
CREATE INDEX IF NOT EXISTS ix_daily_logs_project_id ON daily_logs (project_id);

CREATE TABLE IF NOT EXISTS import_batches (
	id SERIAL NOT NULL, 
	project_id INTEGER, 
	source VARCHAR(50) NOT NULL, 
	kind VARCHAR(20) NOT NULL, 
	filename VARCHAR(255) NOT NULL, 
	row_count INTEGER NOT NULL, 
	skipped INTEGER NOT NULL, 
	status VARCHAR(20) NOT NULL, 
	notes TEXT NOT NULL, 
	imported_by VARCHAR(120) NOT NULL, 
	imported_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id)
);
CREATE INDEX IF NOT EXISTS ix_import_batches_project_id ON import_batches (project_id);

CREATE TABLE IF NOT EXISTS phase_codes (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	code VARCHAR(50) NOT NULL, 
	description VARCHAR(255) NOT NULL, 
	cost_category VARCHAR(1) NOT NULL, 
	budget_hours FLOAT NOT NULL, 
	budget_cost FLOAT NOT NULL, 
	billable BOOLEAN NOT NULL, 
	billing_type VARCHAR(2) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_phase_project_code UNIQUE (project_id, code), 
	FOREIGN KEY(project_id) REFERENCES projects (id)
);
CREATE INDEX IF NOT EXISTS ix_phase_codes_billing_type ON phase_codes (billing_type);
CREATE INDEX IF NOT EXISTS ix_phase_codes_project_id ON phase_codes (project_id);

CREATE TABLE IF NOT EXISTS projections (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	phase_code VARCHAR(50) NOT NULL, 
	as_of_date DATE NOT NULL, 
	cost_to_date FLOAT NOT NULL, 
	committed FLOAT NOT NULL, 
	est_to_complete FLOAT NOT NULL, 
	cost_at_completion FLOAT NOT NULL, 
	hours_to_complete FLOAT NOT NULL, 
	hours_at_completion FLOAT NOT NULL, 
	rate_per_hour FLOAT NOT NULL, 
	rate_basis VARCHAR(10) NOT NULL, 
	pct_complete FLOAT NOT NULL, 
	note TEXT NOT NULL, 
	created_by VARCHAR(120) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id)
);
CREATE INDEX IF NOT EXISTS ix_projections_phase_code ON projections (phase_code);
CREATE INDEX IF NOT EXISTS ix_projections_project_id ON projections (project_id);

CREATE TABLE IF NOT EXISTS sov_items (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	sov_number VARCHAR(50) NOT NULL, 
	description VARCHAR(255) NOT NULL, 
	scheduled_value FLOAT NOT NULL, 
	billed_to_date FLOAT NOT NULL, 
	sort_order INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id)
);
CREATE INDEX IF NOT EXISTS ix_sov_items_project_id ON sov_items (project_id);

CREATE TABLE IF NOT EXISTS tm_tickets (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	ticket_number VARCHAR(60) NOT NULL, 
	title VARCHAR(255) NOT NULL, 
	description TEXT NOT NULL, 
	period_start DATE, 
	period_end DATE, 
	status VARCHAR(30) NOT NULL, 
	signed_by VARCHAR(150) NOT NULL, 
	revision INTEGER NOT NULL, 
	revision_note TEXT NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id)
);
CREATE INDEX IF NOT EXISTS ix_tm_tickets_project_id ON tm_tickets (project_id);

CREATE TABLE IF NOT EXISTS assignment_pushes (
	id SERIAL NOT NULL, 
	assignment_id INTEGER, 
	action VARCHAR(10) NOT NULL, 
	dry_run BOOLEAN NOT NULL, 
	endpoint VARCHAR(255) NOT NULL, 
	payload TEXT NOT NULL, 
	status VARCHAR(12) NOT NULL, 
	http_status INTEGER NOT NULL, 
	response TEXT NOT NULL, 
	external_id VARCHAR(120) NOT NULL, 
	pushed_by VARCHAR(120) NOT NULL, 
	pushed_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(assignment_id) REFERENCES assignments (id)
);
CREATE INDEX IF NOT EXISTS ix_assignment_pushes_assignment_id ON assignment_pushes (assignment_id);

CREATE TABLE IF NOT EXISTS attachments (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	ticket_id INTEGER, 
	kind VARCHAR(30) NOT NULL, 
	reference VARCHAR(120) NOT NULL, 
	vendor VARCHAR(150) NOT NULL, 
	description VARCHAR(255) NOT NULL, 
	filename VARCHAR(255) NOT NULL, 
	stored_path VARCHAR(500) NOT NULL, 
	content_type VARCHAR(100) NOT NULL, 
	size INTEGER NOT NULL, 
	uploaded_by VARCHAR(120) NOT NULL, 
	uploaded_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id), 
	FOREIGN KEY(ticket_id) REFERENCES tm_tickets (id)
);
CREATE INDEX IF NOT EXISTS ix_attachments_project_id ON attachments (project_id);
CREATE INDEX IF NOT EXISTS ix_attachments_ticket_id ON attachments (ticket_id);

CREATE TABLE IF NOT EXISTS client_invoice_lines (
	id SERIAL NOT NULL, 
	invoice_id INTEGER NOT NULL, 
	line_type VARCHAR(4) NOT NULL, 
	sort_order INTEGER NOT NULL, 
	ref VARCHAR(80) NOT NULL, 
	description VARCHAR(300) NOT NULL, 
	scheduled_value FLOAT NOT NULL, 
	previously_billed FLOAT NOT NULL, 
	this_period FLOAT NOT NULL, 
	billed_to_date FLOAT NOT NULL, 
	pct_complete FLOAT NOT NULL, 
	sov_item_id INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(invoice_id) REFERENCES client_invoices (id), 
	FOREIGN KEY(sov_item_id) REFERENCES sov_items (id)
);
CREATE INDEX IF NOT EXISTS ix_client_invoice_lines_invoice_id ON client_invoice_lines (invoice_id);

CREATE TABLE IF NOT EXISTS cost_entries (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	batch_id INTEGER, 
	ticket_id INTEGER, 
	category VARCHAR(1) NOT NULL, 
	rate_type VARCHAR(2) NOT NULL, 
	cost_basis VARCHAR(10) NOT NULL, 
	source VARCHAR(50) NOT NULL, 
	work_date DATE, 
	phase_code VARCHAR(50) NOT NULL, 
	description VARCHAR(255) NOT NULL, 
	resource VARCHAR(150) NOT NULL, 
	class_name VARCHAR(150) NOT NULL, 
	quantity FLOAT NOT NULL, 
	unit VARCHAR(20) NOT NULL, 
	cost_rate FLOAT NOT NULL, 
	cost_amount FLOAT NOT NULL, 
	vendor VARCHAR(150) NOT NULL, 
	reference VARCHAR(120) NOT NULL, 
	external_id VARCHAR(120) NOT NULL, 
	billable BOOLEAN NOT NULL, 
	superseded BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id), 
	FOREIGN KEY(batch_id) REFERENCES import_batches (id), 
	FOREIGN KEY(ticket_id) REFERENCES tm_tickets (id)
);
CREATE INDEX IF NOT EXISTS ix_cost_entries_category ON cost_entries (category);
CREATE INDEX IF NOT EXISTS ix_cost_entries_cost_basis ON cost_entries (cost_basis);
CREATE INDEX IF NOT EXISTS ix_cost_entries_external_id ON cost_entries (external_id);
CREATE INDEX IF NOT EXISTS ix_cost_entries_phase_code ON cost_entries (phase_code);
CREATE INDEX IF NOT EXISTS ix_cost_entries_project_id ON cost_entries (project_id);
CREATE INDEX IF NOT EXISTS ix_cost_entries_superseded ON cost_entries (superseded);
CREATE INDEX IF NOT EXISTS ix_cost_entries_ticket_id ON cost_entries (ticket_id);
CREATE INDEX IF NOT EXISTS ix_cost_entries_work_date ON cost_entries (work_date);

CREATE TABLE IF NOT EXISTS phase_sov_map (
	id SERIAL NOT NULL, 
	project_id INTEGER NOT NULL, 
	phase_code_id INTEGER NOT NULL, 
	sov_item_id INTEGER NOT NULL, 
	cost_category VARCHAR(1) NOT NULL, 
	allocation_pct FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id), 
	FOREIGN KEY(phase_code_id) REFERENCES phase_codes (id), 
	FOREIGN KEY(sov_item_id) REFERENCES sov_items (id)
);
CREATE INDEX IF NOT EXISTS ix_phase_sov_map_phase_code_id ON phase_sov_map (phase_code_id);
CREATE INDEX IF NOT EXISTS ix_phase_sov_map_project_id ON phase_sov_map (project_id);
CREATE INDEX IF NOT EXISTS ix_phase_sov_map_sov_item_id ON phase_sov_map (sov_item_id);

