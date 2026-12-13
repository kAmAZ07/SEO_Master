<?php
declare(strict_types=1);
if (!defined('ABSPATH')) { exit; }

final class SM_V2_WPDB_Store implements SM_V2_Heading_Store, SM_V2_Block_Store {
    private array $tables;
    private bool $in_transaction = false;
    private array $locked_entities = [];
    private array $changed_entities = [];
    private const META = [
        'title' => '_seo_master_meta_title', 'description' => '_seo_master_meta_description', 'jsonld' => '_seo_master_schema_jsonld',
    ];
    private const HEADING_MARKER = 'seo-master-managed-h1';
    private const CONTENT_MAX_BYTES = 262144;

    public function __construct(private SM_V2_SQL $database, private Closure $invalidate_cache) {
        $this->tables = $database->tables();
        sm_v2_keys($this->tables, ['posts', 'meta', 'operations', 'nonces']);
        foreach ($this->tables as $table) {
            if (!is_string($table) || preg_match('/\A[A-Za-z0-9_]{1,64}\z/D', $table) !== 1) { throw new SM_V2_Error('unsupported_storage', 503); }
        }
        if (count(array_unique($this->tables)) !== 4) { throw new SM_V2_Error('unsupported_storage', 503); }
    }

    private function query(string $sql, array $identifiers = [], array $parameters = []): array|int {
        foreach ($identifiers as $identifier) {
            if (!in_array($identifier, $this->tables, true)) { throw new SM_V2_Error('unsupported_storage', 503); }
        }
        return $this->database->query($sql, $identifiers, $parameters);
    }

    public function check_storage(): void {
        $session = $this->query('SELECT @@SESSION.autocommit AS autocommit, @@SESSION.sql_mode AS sql_mode, @@GLOBAL.innodb_flush_log_at_trx_commit AS durable_commit');
        if (($session[0]['autocommit'] ?? null) != 1 || $this->database->character_set() !== 'utf8mb4' ||
            (int) ($session[0]['durable_commit'] ?? 0) !== 1 ||
            preg_match('/(?:^|,)(?:STRICT_TRANS_TABLES|STRICT_ALL_TABLES)(?:,|$)/', $session[0]['sql_mode'] ?? '') !== 1) {
            throw new SM_V2_Error('unsupported_storage', 503);
        }
        // MySQL/MariaDB reject this if a transaction is already active. No nested commit of another plugin's work.
        $this->query('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE');
        $this->check_tables();
    }

    private function check_tables(): void {
        $accounts = $this->query('SELECT CURRENT_USER() AS account');
        // Only directly granted, unambiguous accounts are supported; role-only/complex identities fail closed.
        if (count($accounts) !== 1 || preg_match('/\A([A-Za-z0-9_.-]{1,64})@([A-Za-z0-9_.:%-]{1,255})\z/D', $accounts[0]['account'] ?? '', $account) !== 1) {
            throw new SM_V2_Error('unsupported_storage', 503);
        }
        $grantee = "'" . $account[1] . "'@'" . $account[2] . "'";
        $global_grants = $this->query("SELECT PRIVILEGE_TYPE FROM information_schema.USER_PRIVILEGES WHERE GRANTEE = ? AND PRIVILEGE_TYPE = 'TRIGGER'", [], [$grantee]);
        $schema_grants = $this->query("SELECT PRIVILEGE_TYPE FROM information_schema.SCHEMA_PRIVILEGES WHERE GRANTEE = ? AND TABLE_SCHEMA = DATABASE() AND PRIVILEGE_TYPE = 'TRIGGER'", [], [$grantee]);
        foreach ($this->tables as $name => $table) {
            if ($global_grants === [] && $schema_grants === []) {
                $table_grants = $this->query("SELECT PRIVILEGE_TYPE FROM information_schema.TABLE_PRIVILEGES WHERE GRANTEE = ? AND TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ? AND PRIVILEGE_TYPE = 'TRIGGER'", [], [$grantee, $table]);
                if ($table_grants === []) { throw new SM_V2_Error('unsupported_storage', 503); }
            }
            $rows = $this->query(
                'SELECT ENGINE, TABLE_COLLATION FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?',
                [], [$table]
            );
            if (count($rows) !== 1 || strtoupper($rows[0]['ENGINE'] ?? '') !== 'INNODB' ||
                !str_starts_with($rows[0]['TABLE_COLLATION'] ?? '', 'utf8mb4_')) { throw new SM_V2_Error('unsupported_storage', 503); }
            $triggers = $this->query(
                'SELECT COUNT(*) AS trigger_count FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE() AND EVENT_OBJECT_TABLE = ?',
                [], [$table]
            );
            if ((int) ($triggers[0]['trigger_count'] ?? -1) !== 0) { throw new SM_V2_Error('unsupported_storage', 503); }
            $indexes = $this->query('SHOW INDEX FROM %i', [$table]);
            $primary = array_values(array_filter($indexes, static fn(array $index): bool => $index['Key_name'] === 'PRIMARY'));
            $primary_column = ['posts' => 'ID', 'meta' => 'meta_id', 'operations' => 'operation_id', 'nonces' => 'nonce_hash'][$name];
            if (count($primary) !== 1 || $primary[0]['Column_name'] !== $primary_column ||
                (int) $primary[0]['Non_unique'] !== 0 || $primary[0]['Sub_part'] !== null) { throw new SM_V2_Error('unsupported_storage', 503); }
            if ($name === 'meta' && array_filter($indexes, static fn(array $index): bool =>
                $index['Column_name'] === 'post_id' && (int) $index['Seq_in_index'] === 1 && $index['Sub_part'] === null) === []) {
                throw new SM_V2_Error('unsupported_storage', 503);
            }
            if ($name === 'operations' || $name === 'nonces') {
                $columns = $this->query('SHOW COLUMNS FROM %i', [$table]);
                $types = [];
                foreach ($columns as $column) {
                    $type = strtolower($column['Type']);
                    // MariaDB reports the integer display width; MySQL 8 omits it.
                    // Both describe the same unsigned 64-bit storage, not a narrower/signed type.
                    $types[$column['Field']] = $type === 'bigint(20) unsigned' ? 'bigint unsigned' : $type;
                }
                $expected = $name === 'operations' ?
                    ['operation_id' => 'char(36)', 'request_hash' => 'char(64)', 'receipt' => 'longtext'] :
                    ['nonce_hash' => 'char(64)', 'expires_at' => 'bigint unsigned'];
                foreach ($expected as $column => $type) {
                    if (($types[$column] ?? null) !== $type) { throw new SM_V2_Error('unsupported_storage', 503); }
                }
            }
        }
    }

    public function claim_nonce(string $key_id, string $nonce, int $expires): void {
        if ($this->in_transaction) { throw new SM_V2_Error('needs_reconciliation', 503); }
        try {
            $this->query('INSERT INTO %i (nonce_hash, expires_at) VALUES (?, ?)', [$this->tables['nonces']], [
                hash('sha256', $key_id . "\n" . $nonce), $expires,
            ]);
        } catch (SM_V2_Error $error) {
            if ($error->error_code === 'duplicate_key') { throw new SM_V2_Error('replay', 409); }
            throw $error;
        }
    }

    public function begin(): void {
        if ($this->in_transaction) { throw new SM_V2_Error('needs_reconciliation', 503); }
        $this->query('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE');
        $this->query('START TRANSACTION');
        $this->in_transaction = true;
        try {
            // Transaction-duration metadata locks prevent ALTER switching engines mid-apply.
            foreach ($this->tables as $table) {
                $this->query('SELECT 1 FROM %i LIMIT 0', [$table]);
            }
            $this->check_tables();
        } catch (Throwable $error) {
            try { $this->rollback(); }
            catch (Throwable $rollback_error) { throw new SM_V2_Error('needs_reconciliation', 503); }
            throw $error;
        }
    }
    private function require_transaction(): void {
        if (!$this->in_transaction) { throw new SM_V2_Error('needs_reconciliation', 503); }
    }

    public function lock_operation(string $operation_id, string $request_hash): ?array {
        $this->require_transaction();
        $created = false;
        try {
            $this->query('INSERT INTO %i (operation_id, request_hash, receipt) VALUES (?, ?, NULL)',
                [$this->tables['operations']], [$operation_id, $request_hash]);
            $created = true;
        } catch (SM_V2_Error $error) {
            if ($error->error_code !== 'duplicate_key') { throw $error; }
        }
        $rows = $this->query('SELECT request_hash, receipt FROM %i WHERE operation_id = ? FOR UPDATE', [$this->tables['operations']], [$operation_id]);
        if (count($rows) !== 1) { throw new SM_V2_Error('needs_reconciliation', 503); }
        if (!hash_equals($rows[0]['request_hash'], $request_hash)) { throw new SM_V2_Error('idempotency_conflict', 409); }
        if ($rows[0]['receipt'] === null) {
            if (!$created) { throw new SM_V2_Error('needs_reconciliation', 503); }
            return null;
        }
        return $this->decode_receipt($rows[0]['receipt']);
    }

    public function snapshot(int $entity_id): array {
        $this->require_transaction();
        $posts = $this->query('SELECT ID, post_type, post_status, post_password FROM %i WHERE ID = ? FOR UPDATE', [$this->tables['posts']], [$entity_id]);
        if (count($posts) !== 1 || !in_array($posts[0]['post_type'], ['post', 'page'], true) ||
            $posts[0]['post_status'] !== 'publish' || $posts[0]['post_password'] !== '') { throw new SM_V2_Error('target_not_found', 404); }
        // SERIALIZABLE next-key locks cover absent meta rows too; a concurrent insertion cannot evade CAS.
        $rows = $this->query(
            'SELECT meta_id, meta_key, CASE WHEN BINARY meta_key IN (?, ?, ?) THEN meta_value ELSE NULL END AS meta_value FROM %i WHERE post_id = ? LIMIT 1025 FOR UPDATE',
            [$this->tables['meta']], [self::META['title'], self::META['description'], self::META['jsonld'], $entity_id]
        );
        if (count($rows) > 1024) { throw new SM_V2_Error('unsupported_storage', 503); }
        $fields = ['title' => ['state' => 'missing'], 'description' => ['state' => 'missing'], 'jsonld' => ['state' => 'missing']];
        $seen = [];
        foreach ($rows as $row) {
            $field = array_search(strtolower($row['meta_key']), self::META, true);
            if ($field === false) { continue; }
            if (isset($seen[$field]) || $row['meta_key'] !== self::META[$field] || !is_string($row['meta_value']) ||
                strlen($row['meta_value']) > 8192 || str_contains($row['meta_value'], "\0") || preg_match('//u', $row['meta_value']) !== 1) {
                throw new SM_V2_Error('needs_reconciliation', 503);
            }
            $seen[$field] = true;
            $fields[$field] = ['state' => 'value', 'value' => $row['meta_value']];
        }
        $this->locked_entities[$entity_id] = true;
        return ['entity_id' => $entity_id, 'post_type' => $posts[0]['post_type'], 'post_status' => 'publish', 'fields' => $fields];
    }

    public function assert_target_url(int $entity_id, string $url): void {
        $this->require_transaction();
        if (!isset($this->locked_entities[$entity_id]) || !$this->database instanceof SM_V2_Target_SQL) {
            throw new SM_V2_Error('unsupported_target_binding', 422);
        }
        $this->database->assert_target_url($entity_id, $url);
    }

    public function heading_snapshot(int $entity_id): array {
        $source = $this->load_heading($entity_id);
        return ['heading' => $source['heading'], 'post_content_sha256' => hash('sha256', $source['content'])];
    }

    public function heading_dry_run(int $entity_id, string $before_sha256, string $replacement): array {
        $plan = $this->heading_plan($entity_id, $replacement);
        if (!hash_equals($plan['post_content_sha256'], $before_sha256)) { throw new SM_V2_Error('precondition_conflict', 409); }
        unset($plan['candidate']);
        return $plan;
    }

    private function heading_plan(int $entity_id, string $replacement): array {
        $source = $this->load_heading($entity_id);
        $current_hash = hash('sha256', $source['content']);
        // A noncanonical entity spelling would change bytes on reversal.
        if (substr($source['content'], $source['offset'], $source['length']) !==
            htmlspecialchars($source['heading'], ENT_NOQUOTES | ENT_HTML5, 'UTF-8')) {
            throw new SM_V2_Error('unsupported_managed_heading', 422);
        }
        $candidate = $source['content'];
        if ($source['heading'] !== $replacement) {
            $encoded = htmlspecialchars($replacement, ENT_NOQUOTES | ENT_HTML5, 'UTF-8');
            $candidate = substr_replace($candidate, $encoded, $source['offset'], $source['length']);
            if (strlen($candidate) > self::CONTENT_MAX_BYTES || substr_count($candidate, self::HEADING_MARKER) !== 2) {
                throw new SM_V2_Error('unsupported_managed_heading', 422);
            }
        }
        return [
            'candidate' => $candidate, 'heading' => $source['heading'], 'post_content_sha256' => $current_hash,
            'expected_post_content_sha256' => hash('sha256', $candidate),
        ];
    }

    private function managed_content(int $entity_id, string $marker, string $error): string {
        $this->require_transaction();
        if (!isset($this->locked_entities[$entity_id])) { throw new SM_V2_Error('needs_reconciliation', 503); }
        if (get_template() !== 'twentytwentyfive' || get_stylesheet() !== 'twentytwentyfive') {
            throw new SM_V2_Error($error, 422);
        }
        $rows = $this->query(
            'SELECT CASE WHEN OCTET_LENGTH(post_content) <= ? THEN post_content ELSE NULL END AS post_content FROM %i WHERE ID = ? FOR UPDATE',
            [$this->tables['posts']], [self::CONTENT_MAX_BYTES, $entity_id]
        );
        $content = $rows[0]['post_content'] ?? null;
        if (!is_string($content) || substr_count($content, $marker) !== 2) {
            throw new SM_V2_Error($error, 422);
        }
        return $content;
    }

    public function link_dry_run(int $entity_id, string $anchor, string $destination_url, bool $reverse = false): array {
        $plan = $this->link_plan($entity_id, $anchor, $destination_url, $reverse);
        unset($plan['candidate']);
        return $plan;
    }

    private function link_plan(int $entity_id, string $anchor, string $destination_url, bool $reverse): array {
        $marker = 'seo-master-managed-link';
        $content = $this->managed_content($entity_id, $marker, 'unsupported_managed_link');
        $text = htmlspecialchars($anchor, ENT_NOQUOTES | ENT_HTML5, 'UTF-8');
        $url = htmlspecialchars($destination_url, ENT_QUOTES | ENT_HTML5, 'UTF-8');
        $open = '<p class="seo-master-managed-link">';
        $link = '<a href="' . $url . '">' . $text . '</a>';
        $plain = $open . ($reverse ? $link : $text) . '</p>';
        foreach ((new WP_Block_Parser())->parse($content) as $block) {
            if ($block['blockName'] !== 'core/paragraph' || $block['attrs'] !== ['className' => $marker] ||
                $block['innerBlocks'] !== [] || trim($block['innerHTML']) !== $plain) { continue; }
            $serialized = serialize_block($block);
            $offset = strpos($content, $serialized);
            $inner = strpos($serialized, $plain);
            if ($offset === false || $inner === false) { break; }
            $candidate = substr_replace($content, $reverse ? $text : $link,
                $offset + $inner + strlen($open), strlen($reverse ? $link : $text));
            if (strlen($candidate) > self::CONTENT_MAX_BYTES || substr_count($candidate, $marker) !== 2) { break; }
            return ['candidate' => $candidate, 'post_content_sha256' => hash('sha256', $content),
                    'expected_post_content_sha256' => hash('sha256', $candidate)];
        }
        throw new SM_V2_Error('unsupported_managed_link', 422);
    }

    public function plan_block(array $base, string $field, string $value, ?int $destination, bool $reverse): array {
        $id = $base['entity_id'];
        $desired = ['state' => 'value', 'value' => $value];
        if ($field === 'h1' && $destination === null) {
            $plan = $this->heading_plan($id, sm_v2_text($value, 512));
            $current = ['state' => 'value', 'value' => $plan['heading']];
        } elseif ($field === 'internal_link') {
            $data = sm_v2_decode($value, 8192);
            sm_v2_keys($data, ['anchor', 'position', 'target_url']);
            if ($data['position'] !== 'body' || !is_string($data['target_url']) || strlen($data['target_url']) > 2048 ||
                sm_v2_canonical($data) !== $value) { throw new SM_V2_Error('unsupported_managed_link', 422); }
            if (!$reverse) {
                if ($destination === null || $destination === $id) { throw new SM_V2_Error('invalid_schema', 400); }
                $this->snapshot($destination);
                $this->assert_target_url($destination, $data['target_url']);
            }
            $plan = $this->link_plan($id, sm_v2_text($data['anchor'], 400), $data['target_url'], $reverse);
            $current = ['state' => 'missing'];
            if ($reverse) { [$current, $desired] = [$desired, $current]; }
        } else { throw new SM_V2_Error('unsupported_field', 422); }
        if ($current === $desired) { throw new SM_V2_Error('precondition_conflict', 409); }
        $before = $after = $base;
        $before['fields'] = [$field => $current];
        $after['fields'] = [$field => $desired];
        $before['post_content_sha256'] = $plan['post_content_sha256'];
        $after['post_content_sha256'] = $plan['expected_post_content_sha256'];
        return [$before, $after, $plan['candidate']];
    }

    public function persist_block(array $before, array $after, string $candidate): void {
        $this->require_transaction();
        $id = $before['entity_id'];
        if (!isset($this->locked_entities[$id]) || !hash_equals(hash('sha256', $candidate), $after['post_content_sha256'])) {
            throw new SM_V2_Error('precondition_conflict', 409);
        }
        $affected = $this->query('UPDATE %i SET post_content = ? WHERE ID = ? AND SHA2(post_content, 256) = ?',
            [$this->tables['posts']], [$candidate, $id, $before['post_content_sha256']]);
        $rows = $this->query('SELECT SHA2(post_content, 256) AS digest FROM %i WHERE ID = ? FOR UPDATE',
            [$this->tables['posts']], [$id]);
        if ($affected !== 1 || ($rows[0]['digest'] ?? null) !== $after['post_content_sha256']) {
            throw new SM_V2_Error('storage_postcondition_failed', 503);
        }
        $this->changed_entities[$id] = true;
    }

    private function load_heading(int $entity_id): array {
        $content = $this->managed_content($entity_id, self::HEADING_MARKER, 'unsupported_managed_heading');
        foreach ((new WP_Block_Parser())->parse($content) as $block) {
            $attributes = $block['attrs'] ?? [];
            if ($block['blockName'] !== 'core/heading' || ($attributes['className'] ?? null) !== self::HEADING_MARKER) { continue; }
            $html = trim($block['innerHTML']);
            if (count($attributes) !== 2 || ($attributes['level'] ?? null) !== 1 || $block['innerBlocks'] !== [] ||
                preg_match('~\A<h1 class="wp-block-heading seo-master-managed-h1">([^<]+)</h1>\z~Du',
                    $html, $match, PREG_OFFSET_CAPTURE) !== 1) {
                throw new SM_V2_Error('unsupported_managed_heading', 422);
            }
            $serialized = serialize_block($block);
            $block_offset = strpos($content, $serialized);
            $html_offset = strpos($serialized, $html);
            if ($block_offset === false || $html_offset === false) {
                throw new SM_V2_Error('unsupported_managed_heading', 422);
            }
            [$encoded_heading, $text_offset] = $match[1];
            try {
                $heading = sm_v2_text(html_entity_decode($encoded_heading, ENT_QUOTES | ENT_HTML5, 'UTF-8'), 512);
            } catch (SM_V2_Error $error) {
                throw new SM_V2_Error('unsupported_managed_heading', 422);
            }
            return [
                'heading' => $heading, 'content' => $content, 'offset' => $block_offset + $html_offset + $text_offset,
                'length' => strlen($encoded_heading),
            ];
        }
        throw new SM_V2_Error('unsupported_managed_heading', 422);
    }

    public function write_fields(int $entity_id, array $fields): void {
        $this->require_transaction();
        if (!isset($this->locked_entities[$entity_id])) { throw new SM_V2_Error('needs_reconciliation', 503); }
        if (count($fields) < 1 || count($fields) > 3) { throw new SM_V2_Error('invalid_schema', 400); }
        foreach ($fields as $field => $value) {
            if (!is_string($field) || !isset(self::META[$field]) || !is_array($value) || !isset($value['state'])) { throw new SM_V2_Error('invalid_schema', 400); }
            if ($value['state'] === 'missing') {
                sm_v2_keys($value, ['state']);
            } elseif ($value['state'] === 'value') {
                sm_v2_keys($value, ['state', 'value']);
                if ($field === 'jsonld') { sm_v2_jsonld($value['value']); }
                else { sm_v2_text($value['value'], $field === 'title' ? 512 : 2000); }
            } else { throw new SM_V2_Error('invalid_schema', 400); }
        }
        $this->persist_fields($entity_id, $fields);
    }
    public function restore_fields(int $entity_id, array $fields): void {
        $this->require_transaction();
        if (!isset($this->locked_entities[$entity_id])) { throw new SM_V2_Error('needs_reconciliation', 503); }
        if (count($fields) < 1 || count($fields) > 3) { throw new SM_V2_Error('unsupported_snapshot', 422); }
        foreach ($fields as $field => $state) {
            if (!is_string($field) || !isset(self::META[$field])) { throw new SM_V2_Error('unsupported_snapshot', 422); }
            sm_v2_restore_state($state);
        }
        $this->persist_fields($entity_id, $fields);
    }
    private function persist_fields(int $entity_id, array $fields): void {
        foreach ($fields as $field => $value) {
            $this->query('DELETE FROM %i WHERE post_id = ? AND BINARY meta_key = ?', [$this->tables['meta']], [$entity_id, self::META[$field]]);
            if ($value['state'] === 'value') {
                // Native prepared values are already exact. WP update_post_meta()/wp_unslash() must NOT strip JSON/backslashes here.
                $this->query('INSERT INTO %i (post_id, meta_key, meta_value) VALUES (?, ?, ?)', [$this->tables['meta']], [$entity_id, self::META[$field], $value['value']]);
            }
        }
        $this->changed_entities[$entity_id] = true;
    }
    public function save_operation(string $operation_id, string $request_hash, array $receipt): void {
        $this->require_transaction();
        $affected = $this->query('UPDATE %i SET receipt = ? WHERE operation_id = ? AND request_hash = ? AND receipt IS NULL',
            [$this->tables['operations']], [sm_v2_canonical($receipt), $operation_id, $request_hash]);
        if ($affected !== 1) { throw new SM_V2_Error('needs_reconciliation', 503); }
    }
    private function decode_receipt(string $json): array {
        try { return sm_v2_decode($json, 131072); }
        catch (SM_V2_Error $error) { throw new SM_V2_Error('needs_reconciliation', 503); }
    }
    public function read_operation(string $operation_id): ?array {
        $this->require_transaction();
        $rows = $this->query('SELECT receipt FROM %i WHERE operation_id = ? FOR UPDATE', [$this->tables['operations']], [$operation_id]);
        if ($rows === []) { return null; }
        if (count($rows) !== 1 || $rows[0]['receipt'] === null) { throw new SM_V2_Error('needs_reconciliation', 503); }
        return $this->decode_receipt($rows[0]['receipt']);
    }
    public function schedule_cache_invalidation(int $entity_id): void {
        $this->require_transaction();
        if ($entity_id < 1 || $entity_id > 2147483647) { throw new SM_V2_Error('invalid_schema', 400); }
        // A verified recovery invalidates current cache only; it never restores historical receipt fields.
        $this->changed_entities[$entity_id] = true;
    }
    public function commit(): void {
        $this->require_transaction();
        try { $this->query('COMMIT'); }
        catch (Throwable $error) { throw new SM_V2_Error('needs_reconciliation', 503); }
        $this->in_transaction = false;
        $this->locked_entities = [];
        // Invalidate only after commit; a crash here is a visibility/verification gate, not permission to replay with a new operation.
        try {
            foreach (array_keys($this->changed_entities) as $entity_id) { ($this->invalidate_cache)($entity_id); }
        } catch (Throwable $error) { throw new SM_V2_Error('needs_reconciliation', 503); }
        $this->changed_entities = [];
    }
    public function rollback(): void {
        if ($this->in_transaction) {
            $this->query('ROLLBACK');
            $this->in_transaction = false;
        }
        $this->locked_entities = [];
        $this->changed_entities = [];
    }

    // Called only by separately authorized activation with an explicit install flag, never by REST/readiness.
    public function install_schema(): void {
        $this->query("CREATE TABLE IF NOT EXISTS %i (
            operation_id char(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            request_hash char(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            receipt longtext NULL,
            PRIMARY KEY (operation_id)
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", [$this->tables['operations']]);
        $this->query("CREATE TABLE IF NOT EXISTS %i (
            nonce_hash char(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            expires_at bigint unsigned NOT NULL,
            PRIMARY KEY (nonce_hash)
        ) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", [$this->tables['nonces']]);
        $this->check_storage();
    }
}
