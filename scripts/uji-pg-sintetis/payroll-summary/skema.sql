-- skema MINIMAL untuk GET /api/payroll (kolom yang dirujuk kode); payroll_slip_lines = DDL asli (kolom dipakai). TANPA data produksi.
CREATE TABLE employees (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, name text NOT NULL, pay_group_id uuid);
CREATE TABLE payroll_runs (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, payroll_number text NOT NULL,
  period_start date NOT NULL, period_end date NOT NULL, payment_date date, description text,
  total_basic_salary numeric(15,2) NOT NULL DEFAULT 0, total_allowances numeric(15,2) NOT NULL DEFAULT 0, total_deductions numeric(15,2) NOT NULL DEFAULT 0,
  total_net_salary numeric(15,2) NOT NULL DEFAULT 0, employee_count int NOT NULL DEFAULT 0,
  status text NOT NULL DEFAULT 'draft', run_type text NOT NULL DEFAULT 'regular', created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE payroll_slip_lines (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL,
  payroll_id uuid NOT NULL REFERENCES payroll_runs(id), employee_id uuid NOT NULL REFERENCES employees(id));
