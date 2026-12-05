<?php
declare(strict_types=1);

namespace Tellidar\Data;

/**
 * Read-only access to the local Open Food Facts family mirror (storage/off_mirror.sqlite),
 * built weekly by the tellidar-data GitHub workflow and kept fresh by mirror/server/import.php.
 *
 * Drop-in file for app/src/Data/ (see mirror/INTEGRATION.md). No dependency on other app classes.
 *
 *  - fetch()  : barcode lookup, same return shape as ProductSource::fetch(), plus 'unavailable'
 *               when the file is missing/locked/corrupt (the caller then uses the live API).
 *  - search() : FTS5 name/brand search, Arabic-normalised (alef/ya/ta-marbuta/hamza forms,
 *               harakat, tatweel, Arabic-Indic digits) - the twin of mirror_common.normalize_text.
 *
 * The file is opened read-only and never switched to WAL: the importer swaps it with rename()
 * and applies patches with a rollback journal.
 */
final class MirrorSource
{
    /** Same table as the app's off_products, plus fts_names/fts_brands. */
    private const COLUMNS = 'barcode, source, payload, off_last_modified, fetched_at';

    /** Arabic letter variants (fallback for hosts without intl; with intl NFD already handles hamza forms). */
    private const AR_MAP = [
        "\u{0640}" => '',
        "\u{0622}" => "\u{0627}", "\u{0623}" => "\u{0627}", "\u{0625}" => "\u{0627}", "\u{0671}" => "\u{0627}",
        "\u{0649}" => "\u{064A}", "\u{06CC}" => "\u{064A}",
        "\u{0629}" => "\u{0647}",
        "\u{0624}" => "\u{0648}", "\u{0626}" => "\u{064A}",
        "\u{06A9}" => "\u{0643}",
        "\u{0660}" => '0', "\u{0661}" => '1', "\u{0662}" => '2', "\u{0663}" => '3', "\u{0664}" => '4',
        "\u{0665}" => '5', "\u{0666}" => '6', "\u{0667}" => '7', "\u{0668}" => '8', "\u{0669}" => '9',
        "\u{06F0}" => '0', "\u{06F1}" => '1', "\u{06F2}" => '2', "\u{06F3}" => '3', "\u{06F4}" => '4',
        "\u{06F5}" => '5', "\u{06F6}" => '6', "\u{06F7}" => '7', "\u{06F8}" => '8', "\u{06F9}" => '9',
    ];

    private ?\PDO $pdo = null;

    /** @param list<string> $sources mirror sources the app is ready to display (default OFF + OBF) */
    public function __construct(
        private string $path,
        private array $sources = ['off', 'obf'],
        private int $busyMs = 2000,
    ) {
    }

    /** null when no mirror file is installed (the app then behaves exactly as before). */
    public static function open(?string $path, array $sources = ['off', 'obf']): ?self
    {
        if ($path === null || $path === '' || !is_file($path) || !is_readable($path)) {
            return null;
        }
        return new self($path, $sources);
    }

    private function pdo(): \PDO
    {
        if ($this->pdo === null) {
            $pdo = new \PDO('sqlite:' . $this->path, null, null, [
                \PDO::ATTR_ERRMODE => \PDO::ERRMODE_EXCEPTION,
                \PDO::ATTR_DEFAULT_FETCH_MODE => \PDO::FETCH_ASSOC,
                \PDO::SQLITE_ATTR_OPEN_FLAGS => \PDO::SQLITE_OPEN_READONLY,
            ]);
            $pdo->exec('PRAGMA busy_timeout = ' . max(0, $this->busyMs));
            $this->pdo = $pdo;
        }
        return $this->pdo;
    }

    /**
     * @return array{status:'found',source:string,product:array<string,mixed>,barcode:string,last_modified:?int}
     *        |array{status:'not_found'}|array{status:'unavailable'}
     */
    public function fetch(string $barcode): array
    {
        if (!preg_match('/^\d{8,14}$/', $barcode)) {
            return ['status' => 'not_found'];
        }
        $candidates = [$barcode];
        if (strlen($barcode) === 12) {
            $candidates[] = '0' . $barcode;          // UPC-A stored as EAN-13
        } elseif (strlen($barcode) === 13 && $barcode[0] === '0') {
            $candidates[] = substr($barcode, 1);
        }
        try {
            $stmt = $this->pdo()->prepare('SELECT ' . self::COLUMNS . " FROM off_products WHERE barcode = ? AND status = 'found'");
            foreach ($candidates as $c) {
                $stmt->execute([$c]);
                $row = $stmt->fetch();
                $stmt->closeCursor();
                if (!$row || !in_array((string) $row['source'], $this->sources, true)) {
                    continue;
                }
                $product = self::decodePayload($row['payload']);
                if ($product === null) {
                    continue;
                }
                $product['code'] = (string) $row['barcode'];
                return [
                    'status' => 'found',
                    'source' => (string) $row['source'],
                    'product' => $product,
                    'barcode' => (string) $row['barcode'],
                    'last_modified' => $row['off_last_modified'] !== null ? (int) $row['off_last_modified'] : null,
                ];
            }
        } catch (\PDOException $e) {
            error_log('Tellidar mirror unavailable: ' . $e->getMessage());
            $this->pdo = null;
            return ['status' => 'unavailable'];
        }
        return ['status' => 'not_found'];
    }

    /**
     * Name/brand search. Best matches first; among the 200 best text matches, products with an
     * image, ingredients and nutrition come first.
     * @return list<array{barcode:string,source:string,product:array<string,mixed>}>
     */
    public function search(string $query, int $limit = 24): array
    {
        $match = self::ftsQuery($query);
        if ($match === null) {
            return [];
        }
        $limit = max(1, min(50, $limit));
        $in = implode(',', array_fill(0, count($this->sources), '?'));
        try {
            $stmt = $this->pdo()->prepare(
                "SELECT barcode, source, payload FROM (
                    SELECT p.barcode, p.source, p.payload, p.has_image + p.has_ingredients + p.has_nutrition AS richness,
                           bm25(off_products_fts, 4.0, 1.0) AS score
                    FROM off_products_fts JOIN off_products p ON p.rowid = off_products_fts.rowid
                    WHERE off_products_fts MATCH ? AND p.status = 'found' AND p.source IN ($in)
                    ORDER BY score LIMIT 200
                 ) ORDER BY richness DESC, score ASC LIMIT $limit"
            );
            $stmt->execute(array_merge([$match], $this->sources));
            $out = [];
            foreach ($stmt->fetchAll() as $r) {
                $p = self::decodePayload($r['payload']);
                if ($p !== null) {
                    $p['code'] = (string) $r['barcode'];
                    $out[] = ['barcode' => (string) $r['barcode'], 'source' => (string) $r['source'], 'product' => $p];
                }
            }
            return $out;
        } catch (\PDOException $e) {
            error_log('Tellidar mirror search failed: ' . $e->getMessage());
            $this->pdo = null;
            return [];
        }
    }

    /** Build id, build time, patches applied, row count (for an admin/status page). @return array<string,string> */
    public function info(): array
    {
        try {
            $rows = $this->pdo()->query('SELECT k, v FROM mirror_meta')->fetchAll();
            $out = [];
            foreach ($rows as $r) {
                $out[(string) $r['k']] = (string) $r['v'];
            }
            return $out;
        } catch (\PDOException) {
            return [];
        }
    }

    /**
     * Stored payload -> the product array the app's Product class expects (API v2 field names).
     * Payloads are zlib-compressed JSON (or plain JSON, which always starts with "{"); the 200 px
     * front image URL is rebuilt from the 400 px one when the build left it out to save space.
     * @return array<string,mixed>|null
     */
    public static function decodePayload(mixed $stored): ?array
    {
        if (!is_string($stored) || $stored === '') {
            return null;
        }
        if ($stored[0] !== '{') {
            $stored = @gzuncompress($stored);
            if ($stored === false) {
                return null;
            }
        }
        $p = json_decode($stored, true);
        if (!is_array($p)) {
            return null;
        }
        $big = $p['image_front_url'] ?? null;
        if (!isset($p['image_front_small_url']) && is_string($big) && str_ends_with($big, '.400.jpg')) {
            $p['image_front_small_url'] = substr($big, 0, -8) . '.200.jpg';
        }
        return $p;
    }

    /** Search normaliser. MUST stay identical to build/mirror_common.py normalize_text(). */
    public static function normalize(string $s): string
    {
        if ($s === '') {
            return '';
        }
        $s = mb_convert_encoding($s, 'UTF-8', 'UTF-8'); // scrub invalid UTF-8 (preg /u would fail)
        $intl = class_exists(\Normalizer::class);
        if ($intl) {
            $s = \Normalizer::normalize($s, \Normalizer::FORM_KC) ?: $s;
        }
        $s = mb_strtolower($s, 'UTF-8');
        if ($intl) {
            $s = \Normalizer::normalize($s, \Normalizer::FORM_D) ?: $s;
        }
        $s = preg_replace('/\p{Mn}+/u', '', $s) ?? '';
        $s = strtr($s, self::AR_MAP);
        $s = preg_replace('/[^\p{L}\p{N}]+/u', ' ', $s) ?? '';
        return trim(preg_replace('/ {2,}/', ' ', $s) ?? '');
    }

    /** FTS5 MATCH expression: every word must match, as a prefix when it has 2+ letters. */
    public static function ftsQuery(string $q, int $maxTerms = 8): ?string
    {
        $norm = self::normalize($q);
        if ($norm === '') {
            return null;
        }
        $terms = array_slice(explode(' ', $norm), 0, $maxTerms);
        // Terms contain only letters and digits (no quotes), so quoting them is safe.
        return implode(' ', array_map(static fn(string $t) => mb_strlen($t) >= 2 ? '"' . $t . '"*' : '"' . $t . '"', $terms));
    }
}
