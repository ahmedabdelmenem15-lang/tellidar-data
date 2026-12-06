<?php
declare(strict_types=1);

/**
 * Tellidar web-found products importer for Hostinger cron (standalone PHP 8.3, no Composer).
 *
 *   php import-webfound.php                       (reads import-config.php next to this file)
 *   php import-webfound.php --config=FILE [--status] [--force] [--allow-drop]
 *
 * Every 30 minutes: fetch webfound/records.jsonl of the public tellidar-data repository (written by a
 * scheduled task that looks products up on the open web), validate EVERY line strictly, keep the
 * newest record per barcode, and install the result atomically as storage/webfound.sqlite, where the
 * app's WebFoundSource reads it. The file is separate from the mirror and from the app's tables.
 *
 *   1. Conditional GET (If-None-Match / If-Modified-Since): 304 = nothing to do.
 *   2. Each line → Tellidar\Data\WebFound::validate() from the installed app (barcode 8–14 digits with a
 *      valid check digit, kind enum, https source URL with a real host name, text lengths, found_at,
 *      numeric ranges, the label reader's ingredient isolation + gates, the additive detector on the
 *      isolated text, complete and plausible nutrition (Analyzer §11.2 checks, per-serving suspicion)).
 *   3. next.sqlite → row count + meta check → rename() over the live file (atomic).
 *
 * Exit codes: 0 ok (installed, or nothing new), 1 error, 3 refused by the row-count guard.
 */

const WEBFOUND_IMPORTER_VERSION = '1.0';

final class WebFoundImportError extends RuntimeException
{
}

final class WebFoundImporter
{
    private array $state = [];
    private string $dir;

    public function __construct(private array $cfg, private array $opts = [])
    {
        $this->dir = rtrim($cfg['webfound_work_dir'], '/');
    }

    public function run(): int
    {
        if (!is_dir($this->dir) && !mkdir($this->dir, 0775, true) && !is_dir($this->dir)) {
            $this->log('ERROR cannot create ' . $this->dir);
            return 1;
        }
        $lock = fopen($this->dir . '/import-webfound.lock', 'c');
        if ($lock === false || !flock($lock, LOCK_EX | LOCK_NB)) {
            $this->log('another web-found import is still running; nothing to do');
            return 0;
        }
        try {
            $this->state = $this->loadState();
            if (isset($this->opts['status'])) {
                echo json_encode([
                    'db_path' => $this->cfg['webfound_db_path'],
                    'db_exists' => is_file($this->cfg['webfound_db_path']),
                    'installed' => $this->state['installed'] ?? null,
                    'last_check' => $this->state['last_check'] ?? null,
                ], JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES), PHP_EOL;
                return 0;
            }
            $this->loadApp();
            $src = $this->dir . '/records.jsonl';
            $fetched = $this->fetch($src);
            $this->state['last_check'] = time();
            if (!$fetched && is_file($this->cfg['webfound_db_path']) && !isset($this->opts['force'])) {
                $this->log('records.jsonl not modified');
                $this->saveState();
                return 0;
            }
            if (!is_file($src)) {
                throw new WebFoundImportError('no records.jsonl downloaded');
            }
            $this->install($src);
            $this->saveState();
            return 0;
        } catch (WebFoundImportError $e) {
            $this->log('ERROR ' . $e->getMessage());
            $this->saveState();
            return $e->getCode() ?: 1;
        } catch (Throwable $e) {
            $this->log('ERROR ' . get_class($e) . ': ' . $e->getMessage());
            $this->saveState();
            return 1;
        } finally {
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }

    /** The app's own validators (same rules as the pages): Tellidar\ classes from app_root/src. */
    private function loadApp(): void
    {
        $root = rtrim((string) $this->cfg['app_root'], '/');
        if ($root === '' || !is_file($root . '/src/Data/WebFound.php')) {
            throw new WebFoundImportError("app_root $root does not contain src/Data/WebFound.php (update the app first)");
        }
        if (!defined('TELLIDAR_ROOT')) {
            define('TELLIDAR_ROOT', $root);
        }
        spl_autoload_register(static function (string $class) use ($root): void {
            if (str_starts_with($class, 'Tellidar\\')) {
                $f = $root . '/src/' . str_replace('\\', '/', substr($class, 9)) . '.php';
                if (is_file($f)) {
                    require $f;
                }
            }
        });
        mb_internal_encoding('UTF-8');
    }

    /** Conditional GET into $dest. false = 304 (unchanged). */
    private function fetch(string $dest): bool
    {
        $url = (string) $this->cfg['webfound_url'];
        $scheme = strtolower((string) parse_url($url, PHP_URL_SCHEME));
        if ($scheme !== 'https' && !($scheme === 'http' && !empty($this->cfg['allow_http']))) {
            throw new WebFoundImportError("refusing non-HTTPS URL $url");
        }
        $headers = ['Accept: text/plain, application/x-ndjson, */*'];
        if (!isset($this->opts['force']) && is_file($this->cfg['webfound_db_path'])) {
            if (!empty($this->state['etag'])) {
                $headers[] = 'If-None-Match: ' . $this->state['etag'];
            }
            if (!empty($this->state['last_modified'])) {
                $headers[] = 'If-Modified-Since: ' . $this->state['last_modified'];
            }
        }
        $tmp = $dest . '.part';
        $fh = fopen($tmp, 'wb');
        $max = (int) $this->cfg['webfound_max_bytes'];
        $got = 0;
        $resp = [];
        $protocols = CURLPROTO_HTTPS | (!empty($this->cfg['allow_http']) ? CURLPROTO_HTTP : 0);
        $ch = curl_init($url);
        curl_setopt_array($ch, [
            CURLOPT_FOLLOWLOCATION => true,
            CURLOPT_MAXREDIRS => 3,
            CURLOPT_PROTOCOLS => $protocols,
            CURLOPT_REDIR_PROTOCOLS => $protocols,
            CURLOPT_USERAGENT => $this->cfg['user_agent'],
            CURLOPT_CONNECTTIMEOUT => 20,
            CURLOPT_TIMEOUT => 120,
            CURLOPT_SSL_VERIFYPEER => true,
            CURLOPT_SSL_VERIFYHOST => 2,
            CURLOPT_ENCODING => '',
            CURLOPT_HTTPHEADER => $headers,
            CURLOPT_HEADERFUNCTION => static function ($ch, string $line) use (&$resp): int {
                $p = strpos($line, ':');
                if ($p !== false) {
                    $resp[strtolower(trim(substr($line, 0, $p)))] = trim(substr($line, $p + 1));
                }
                return strlen($line);
            },
            CURLOPT_WRITEFUNCTION => static function ($ch, string $data) use ($fh, $max, &$got): int {
                $got += strlen($data);
                return $got > $max ? 0 : (int) fwrite($fh, $data);
            },
        ]);
        curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        $errno = curl_errno($ch);
        curl_close($ch);
        fclose($fh);
        if ($code === 304) {
            @unlink($tmp);
            return false;
        }
        if ($got > $max) {
            @unlink($tmp);
            throw new WebFoundImportError("records.jsonl is larger than webfound_max_bytes ($max)");
        }
        if ($errno !== 0 || $code !== 200) {
            @unlink($tmp);
            throw new WebFoundImportError("GET $url failed: HTTP $code, curl $errno");
        }
        rename($tmp, $dest);
        $this->state['etag'] = $resp['etag'] ?? null;
        $this->state['last_modified'] = $resp['last-modified'] ?? null;
        return true;
    }

    private function install(string $src): void
    {
        $kbDir = rtrim((string) $this->cfg['kb_dir'], '/');
        $kb = is_dir($kbDir . '/additives') ? new Tellidar\Knowledge\AdditiveKb($kbDir . '/additives', null) : null;
        if ($kb === null) {
            throw new WebFoundImportError("knowledge base not found in $kbDir/additives (set kb_dir)");
        }
        $now = time();
        $keep = [];
        $rejected = [];
        $samples = [];
        $lines = 0;
        $fh = fopen($src, 'rb');
        while (($line = fgets($fh, 1 << 20)) !== false) {
            $line = trim($line);
            if ($line === '') {
                continue;
            }
            $lines++;
            $rec = strlen($line) <= 65536 ? json_decode($line, true) : null;
            [$row, $why] = $rec === null ? [null, 'json'] : Tellidar\Data\WebFound::validate($rec, $kb, $now);
            if ($row === null) {
                $rejected[$why] = ($rejected[$why] ?? 0) + 1;
                if (count($samples) < 20) {
                    $samples[] = (is_array($rec) && is_string($rec['barcode'] ?? null) ? substr($rec['barcode'], 0, 14) : '?') . ':' . $why;
                }
                continue;
            }
            // Newest per barcode: later found_at wins; same time → the later line (the file is newest last).
            $old = $keep[$row['barcode']] ?? null;
            if ($old === null || $row['found_at'] >= $old['found_at']) {
                $keep[$row['barcode']] = $row;
            }
        }
        fclose($fh);
        $rows = count($keep);
        $prev = (int) ($this->state['installed']['rows'] ?? 0);
        if ($prev > 20 && $rows < $prev * (float) $this->cfg['webfound_min_ratio'] && !isset($this->opts['allow-drop'])) {
            throw new WebFoundImportError("records.jsonl gives $rows valid products, installed has $prev: refused (use --allow-drop after checking)", 3);
        }
        $next = $this->dir . '/next.sqlite';
        @unlink($next);
        $pdo = new PDO('sqlite:' . $next, null, null, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
        $pdo->exec('CREATE TABLE webfound (barcode TEXT NOT NULL PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, brand TEXT NULL,
            ingredients_text TEXT NULL, lang TEXT NULL, nutriments TEXT NULL, nutrition_note TEXT NULL, serving_size TEXT NULL, serving_qty REAL NULL,
            source_url TEXT NOT NULL, source_domain TEXT NOT NULL, source_title TEXT NULL, found_at INTEGER NOT NULL, confidence TEXT NOT NULL,
            additives TEXT NOT NULL DEFAULT \'\')');
        $pdo->exec('CREATE TABLE meta (k TEXT NOT NULL PRIMARY KEY, v TEXT NULL)');
        $cols = ['barcode', 'kind', 'name', 'brand', 'ingredients_text', 'lang', 'nutriments', 'nutrition_note', 'serving_size', 'serving_qty',
            'source_url', 'source_domain', 'source_title', 'found_at', 'confidence', 'additives'];
        $ins = $pdo->prepare('INSERT INTO webfound (' . implode(',', $cols) . ') VALUES (' . implode(',', array_fill(0, count($cols), '?')) . ')');
        $pdo->beginTransaction();
        foreach ($keep as $r) {
            $ins->execute(array_map(static fn(string $c) => $r[$c], $cols));
        }
        $sha = hash_file('sha256', $src);
        $meta = ['kind' => 'tellidar-webfound', 'format' => '1', 'built_at' => (string) $now, 'rows' => (string) $rows, 'lines' => (string) $lines,
            'rejected' => json_encode($rejected), 'source_sha256' => $sha, 'importer' => WEBFOUND_IMPORTER_VERSION];
        $m = $pdo->prepare('INSERT INTO meta (k, v) VALUES (?, ?)');
        foreach ($meta as $k => $v) {
            $m->execute([$k, $v]);
        }
        $pdo->commit();
        $check = (int) $pdo->query('SELECT COUNT(*) FROM webfound')->fetchColumn();
        $ok = $pdo->query('PRAGMA integrity_check')->fetchColumn();
        $pdo = null;
        if ($check !== $rows || $ok !== 'ok') {
            @unlink($next);
            throw new WebFoundImportError("next.sqlite check failed ($check rows, integrity $ok)");
        }
        $db = $this->cfg['webfound_db_path'];
        if (!is_dir(dirname($db))) {
            throw new WebFoundImportError('webfound_db_path folder ' . dirname($db) . ' does not exist');
        }
        if (!rename($next, $db)) {
            throw new WebFoundImportError("cannot rename $next to $db");
        }
        @chmod($db, 0664);
        $this->state['installed'] = ['rows' => $rows, 'lines' => $lines, 'rejected' => $rejected, 'source_sha256' => $sha, 'installed_at' => $now];
        $this->log("installed $rows web-found products from $lines lines" . ($rejected ? ' (rejected: ' . json_encode($rejected) . '; e.g. ' . implode(' ', $samples) . ')' : ''));
    }

    private function loadState(): array
    {
        $f = $this->dir . '/state.json';
        $s = is_file($f) ? json_decode((string) file_get_contents($f), true) : null;
        return is_array($s) ? $s : [];
    }

    private function saveState(): void
    {
        $f = $this->dir . '/state.json';
        file_put_contents($f . '.tmp', json_encode($this->state, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES));
        rename($f . '.tmp', $f);
    }

    public function log(string $msg): void
    {
        $line = gmdate('Y-m-d H:i:s') . ' [webfound] ' . $msg . PHP_EOL;
        echo $line;
        $file = $this->cfg['log_file'] ?? '';
        if ($file !== '') {
            if (is_file($file) && filesize($file) > 5 * 1024 * 1024) {
                @rename($file, $file . '.1');
            }
            @file_put_contents($file, $line, FILE_APPEND | LOCK_EX);
        }
    }
}

if (PHP_SAPI !== 'cli') {
    http_response_code(404);
    exit;
}

$opts = getopt('', ['config:', 'status', 'force', 'allow-drop', 'help']);
if (isset($opts['help'])) {
    echo "php import-webfound.php --config=FILE [--status] [--force] [--allow-drop]\n";
    exit(0);
}
$cfg = [
    'webfound_url' => 'https://raw.githubusercontent.com/ahmedabdelmenem15-lang/tellidar-data/main/webfound/records.jsonl',
    'webfound_db_path' => '',
    'webfound_work_dir' => '',
    'app_root' => '',
    'kb_dir' => '',
    'log_file' => '',
    'webfound_min_ratio' => 0.5,
    'webfound_max_bytes' => 50 * 1024 * 1024,
    'allow_http' => false,
    'user_agent' => 'Tellidar-WebFound-Import/' . WEBFOUND_IMPORTER_VERSION . ' (+https://tellidar.com)',
];
$file = $opts['config'] ?? __DIR__ . '/import-config.php';
if (is_file($file)) {
    $loaded = require $file;
    if (is_array($loaded)) {
        $cfg = array_replace($cfg, array_intersect_key($loaded, $cfg + ['work_dir' => 1, 'db_path' => 1]));
        // Defaults next to the mirror: storage/webfound.sqlite beside storage/off_mirror.sqlite.
        if ($cfg['webfound_db_path'] === '' && is_string($loaded['db_path'] ?? null)) {
            $cfg['webfound_db_path'] = dirname($loaded['db_path']) . '/webfound.sqlite';
        }
        if ($cfg['webfound_work_dir'] === '' && is_string($loaded['work_dir'] ?? null)) {
            $cfg['webfound_work_dir'] = dirname(rtrim($loaded['work_dir'], '/')) . '/webfound-work';
        }
    }
}
if ($cfg['webfound_db_path'] === '' || $cfg['webfound_work_dir'] === '') {
    fwrite(STDERR, "webfound_db_path / webfound_work_dir missing (see import-config.sample.php)\n");
    exit(1);
}
// The app is tellidar-app/ (the folder that holds storage/); its knowledge base is tellidar-app/data/.
if ($cfg['app_root'] === '') {
    $cfg['app_root'] = dirname(dirname($cfg['webfound_db_path']));
}
if ($cfg['kb_dir'] === '') {
    $cfg['kb_dir'] = rtrim($cfg['app_root'], '/') . '/data';
}
exit((new WebFoundImporter($cfg, $opts))->run());
