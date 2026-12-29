CREATE TABLE `relay_commands` (
	`seq` integer PRIMARY KEY AUTOINCREMENT NOT NULL,
	`id` text NOT NULL,
	`method` text NOT NULL,
	`path` text NOT NULL,
	`request_hash` text NOT NULL,
	`body_json` text,
	`created_at` integer NOT NULL,
	`expires_at` integer NOT NULL,
	`state` text DEFAULT 'pending' NOT NULL,
	`lease_token` text,
	`lease_owner` text,
	`lease_until` integer,
	`attempts` integer DEFAULT 0 NOT NULL,
	`completed_at` integer,
	`response_status` integer,
	`response_json` text,
	`receipt_hash` text,
	CONSTRAINT "relay_command_state" CHECK("relay_commands"."state" IN ('pending', 'claimed', 'completed', 'expired')),
	CONSTRAINT "relay_command_status" CHECK("relay_commands"."response_status" IS NULL OR "relay_commands"."response_status" BETWEEN 200 AND 599)
);
--> statement-breakpoint
CREATE UNIQUE INDEX `relay_command_id` ON `relay_commands` (`id`);--> statement-breakpoint
CREATE INDEX `relay_command_queue` ON `relay_commands` (`state`,`seq`);--> statement-breakpoint
CREATE INDEX `relay_command_lease` ON `relay_commands` (`lease_until`);--> statement-breakpoint
CREATE INDEX `relay_command_expiry` ON `relay_commands` (`expires_at`);--> statement-breakpoint
CREATE INDEX `relay_command_retention` ON `relay_commands` (`completed_at`);--> statement-breakpoint
CREATE TABLE `relay_pc_state` (
	`singleton` integer PRIMARY KEY NOT NULL,
	`owner_id` text NOT NULL,
	`owner_until` integer NOT NULL,
	`seen_at` integer NOT NULL,
	`health_json` text NOT NULL,
	CONSTRAINT "relay_pc_singleton" CHECK("relay_pc_state"."singleton" = 1)
);
