<?php
declare(strict_types=1);

/**
 * Tellidar auto-OCR importer for Hostinger cron (standalone PHP 8.3, no Composer).
 *
 *   php import-ocr.php                       (reads import-config.php next to this file)
 *   php import-ocr.php --config=FILE [--status] [--force] [--allow-drop]
 *
 * Installs the small SQLite file the auto-OCR workflow publishes (table auto_ocr: ingredient lists
 * and nutrition values read automatically from Open Food Facts family pack photos) as
 * storage/auto_ocr.sqlite, where the app's AutoOcrSource reads it. The file is separate from the
 * mirror: the mirror stays a pure copy of the open databases.
 *
 *   1. GET auto-ocr-index.json (fixed release tag "auto-ocr" of the public data repo).
 *   2. New build? Resumable download (Range) -> sha256 of the .gz -> inflate -> sha256 + size of the
 *      database -> meta/build id/row count check -> rename() over the live file (atomic).
 *   Each run does what fits in `time_budget` seconds and continues on the next cron run.
 *
 * Exit codes: 0 ok (finished or progressed), 1 error, 3 refused by the row-count guard,
 * 4 integrity failure.
 */

const OCR_IMPORTER_VERSION = '1.0';

final class OcrImportError extends RuntimeException
{
}

final class OcrImporter
{
    private array $state = [];
    private float $deadline;
    private string $dir;

    public function __construct(private array $cfg, private array $opts = [])
    {
        $this->deadline = microtime(true) + (float) $cfg['time_budget'];
        $this->dir = rtrim($cfg['ocr_work_dir'], '/');
    }

    public function run(): int
    {
        if (!is_dir($this->dir) && !mkdir($this->dir, 0775, true) && !is_dir($this->dir)) {
            $this->log('ERROR cannot create ' . $this->dir);
            return 1;
        }
        $lock = fopen($this->dir . '/import-ocr.lock', 'c');
        if ($lock === false || !flock($lock, LOCK_EX | LOCK_NB)) {
            $this->log('another OCR import is still running; nothing to do');
            return 0;
        }
        try {
            $this->state = $this->loadState();
            if (isset($this->opts['status'])) {
                echo json_encode([
                    'db_path' => $this->cfg['ocr_db_path'],
                    'db_exists' => is_file($this->cfg['ocr_db_path']),
                    'installed' => $this->state['installed'] ?? null,
                ], JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES), PHP_EOL;
                return 0;
            }
            $index = $this->fetchIndex();
            $inst = $this->state['installed'] ?? null;
            if ($inst !== null && !is_file($this->cfg['ocr_db_path'])) {
                $inst = null;
            }
            if ($inst !== null && $inst['build_id'] === $index['build_id'] && !isset($this->opts['force'])) {
                $this->log('auto-OCR build ' . $index['build_id'] . ' already installed');
                return 0;
            }
            $this->install($index);
            $this->saveState();
            return 0;
        } catch (OcrImportError $e) {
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

    private function fetchIndex(): array
    {
        $body = $this->httpGet($this->cfg['ocr_index_url']);
        $i = json_decode($body, true);
        if (!is_array($i) || ($i['kind'] ?? '') !== 'tellidar-auto-ocr' || (int) ($i['format'] ?? 0) !== 1) {
            throw new OcrImportError('not an auto-OCR index');
        }
        foreach (['build_id', 'file', 'gz_sha256', 'db_sha256'] as $k) {
            if (!is_string($i[$k] ?? null) || $i[$k] === '') {
                throw new OcrImportError("index: missing $k");
            }
        }
        if (!preg_match('/^[0-9A-Za-z._-]{1,64}$/', $i['build_id']) || !preg_match('/^tellidar-auto-ocr-[0-9A-Za-z._-]{1,64}\.sqlite\.gz$/', $i['file'])
            || !preg_match('/^[0-9a-f]{64}$/', $i['gz_sha256']) || !preg_match('/^[0-9a-f]{64}$/', $i['db_sha256'])) {
            throw new OcrImportError('index: malformed build id, file name or checksum');
        }
        foreach (['gz_size', 'db_size', 'rows'] as $k) {
            if (!is_int($i[$k] ?? null) || $i[$k] < 0) {
                throw new OcrImportError("index: bad $k");
            }
        }
        if ($i['db_size'] > (int) $this->cfg['ocr_max_bytes']) {
            throw new OcrImportError('index: database larger than ocr_max_bytes');
        }
        return $i;
    }

    private function install(array $i): bool
    {
        $base = is_string($i['asset_base_url'] ?? null) && $i['asset_base_url'] !== ''
            ? rtrim($i['asset_base_url'], '/') . '/'
            : preg_replace('#/[^/]*$#', '/', $this->cfg['ocr_index_url']);
        $gz = $this->dir . '/' . $i['file'];
        $p = $this->state['pending'] ?? null;
        if ($p === null || $p['build_id'] !== $i['build_id']) {
            foreach (glob($this->dir . '/tellidar-auto-ocr-*.sqlite.gz') ?: [] as $old) {
                if ($old !== $gz) {
                    @unlink($old);
                }
            }
            @unlink($this->dir . '/next.sqlite');
            $this->state['pending'] = ['build_id' => $i['build_id'], 'attempts' => 0];
        }
        if (!$this->download($base . $i['file'], $gz, $i['gz_size'])) {
            $this->log('download in progress: ' . (is_file($gz) ? filesize($gz) : 0) . ' of ' . $i['gz_size'] . ' bytes');
            return false;
        }
        if (hash_file('sha256', $gz) !== $i['gz_sha256']) {
            @unlink($gz);
            $this->state['pending']['attempts'] = ($this->state['pending']['attempts'] ?? 0) + 1;
            throw new OcrImportError('checksum mismatch for ' . $i['file'] . ' (deleted; retried next run)', 4);
        }
        if ($this->timeLeft() < 20) {
            return false;
        }
        $next = $this->dir . '/next.sqlite';
        [$sha, $size] = $this->inflate($gz, $next, (int) $this->cfg['ocr_max_bytes']);
        if ($sha !== $i['db_sha256'] || $size !== $i['db_size']) {
            @unlink($next);
            throw new OcrImportError('inflated database does not match the index', 4);
        }
        $rows = $this->verify($next, $i);
        $prev = (int) ($this->state['installed']['rows'] ?? 0);
        if ($prev > 1000 && $rows < $prev * (float) $this->cfg['ocr_min_ratio'] && !isset($this->opts['allow-drop'])) {
            @unlink($next);
            throw new OcrImportError("new auto-OCR build has $rows rows, installed has $prev: refused (use --allow-drop after checking)", 3);
        }
        $db = $this->cfg['ocr_db_path'];
        @unlink($db . '-journal');
        if (!rename($next, $db)) {
            throw new OcrImportError("cannot rename $next to $db");
        }
        @chmod($db, 0664);
        @unlink($gz);
        $this->state['installed'] = ['build_id' => $i['build_id'], 'rows' => $rows, 'installed_at' => time(), 'db_sha256' => $i['db_sha256']];
        unset($this->state['pending']);
        $this->log("installed auto-OCR build {$i['build_id']}: $rows rows");
        return true;
    }

    /** @return array{0:string,1:int} sha256 and size of the inflated file */
    private function inflate(string $gz, string $target, int $max): array
    {
        $in = gzopen($gz, 'rb');
        $out = fopen($target, 'wb');
        if ($in === false || $out === false) {
            throw new OcrImportError("cannot open $gz or $target");
        }
        $h = hash_init('sha256');
        $n = 0;
        while (!gzeof($in)) {
            $chunk = gzread($in, 4 * 1024 * 1024);
            if ($chunk === false) {
                break;
            }
            $n += strlen($chunk);
            if ($n > $max) {
                break;
            }
            hash_update($h, $chunk);
            fwrite($out, $chunk);
        }
        gzclose($in);
        fclose($out);
        return [$n > $max ? 'too-large' : hash_final($h), $n];
    }

    private function verify(string $path, array $i): int
    {
        $pdo = new PDO('sqlite:' . $path, null, null, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION, PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READONLY]);
        $meta = [];
        foreach ($pdo->query('SELECT k, v FROM meta') as $r) {
            $meta[$r['k']] = $r['v'];
        }
        if (($meta['kind'] ?? '') !== 'tellidar-auto-ocr' || ($meta['build_id'] ?? '') !== $i['build_id']) {
            throw new OcrImportError('database meta does not match the index', 4);
        }
        $rows = (int) $pdo->query('SELECT COUNT(*) FROM auto_ocr')->fetchColumn();
        if ($rows !== $i['rows']) {
            throw new OcrImportError("database has $rows rows, index says {$i['rows']}", 4);
        }
        $cols = array_column($pdo->query('PRAGMA table_info(auto_ocr)')->fetchAll(PDO::FETCH_ASSOC), 'name');
        foreach (['barcode', 'field', 'source', 'kind', 'text', 'nutriments', 'confidence', 'image_url'] as $c) {
            if (!in_array($c, $cols, true)) {
                throw new OcrImportError("auto_ocr has no column $c", 4);
            }
        }
        return $rows;
    }

    // ------------------------------------------------------------------ HTTP (same rules as import.php)

    private function curl(string $url, int $timeout)
    {
        $scheme = strtolower((string) parse_url($url, PHP_URL_SCHEME));
        if ($scheme !== 'https' && !($scheme === 'http' && !empty($this->cfg['allow_http']))) {
            throw new OcrImportError("refusing non-HTTPS URL $url");
        }
        $ch = curl_init($url);
        $protocols = CURLPROTO_HTTPS | (!empty($this->cfg['allow_http']) ? CURLPROTO_HTTP : 0);
        curl_setopt_array($ch, [
            CURLOPT_FOLLOWLOCATION => true,
            CURLOPT_MAXREDIRS => 5,
            CURLOPT_PROTOCOLS => $protocols,
            CURLOPT_REDIR_PROTOCOLS => $protocols,
            CURLOPT_USERAGENT => $this->cfg['user_agent'],
            CURLOPT_CONNECTTIMEOUT => 20,
            CURLOPT_TIMEOUT => max(1, $timeout),
            CURLOPT_LOW_SPEED_LIMIT => 10240,
            CURLOPT_LOW_SPEED_TIME => 60,
            CURLOPT_SSL_VERIFYPEER => true,
            CURLOPT_SSL_VERIFYHOST => 2,
        ]);
        return $ch;
    }

    private function httpGet(string $url): string
    {
        $ch = $this->curl($url, 60);
        curl_setopt($ch, CURLOPT_RETURNTRANSFER, true);
        $body = curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        curl_close($ch);
        if ($body === false || $code !== 200) {
            throw new OcrImportError("GET $url failed: HTTP $code");
        }
        return (string) $body;
    }

    private function download(string $url, string $dest, int $size): bool
    {
        clearstatcache(true, $dest);
        $have = is_file($dest) ? (int) filesize($dest) : 0;
        if ($have > $size) {
            unlink($dest);
            $have = 0;
        }
        if ($have === $size) {
            return true;
        }
        $timeout = (int) floor($this->timeLeft() - 30);
        if ($timeout < 5) {
            return false;
        }
        $fh = fopen($dest, 'ab');
        $ch = $this->curl($url, $timeout);
        $restart = false;
        curl_setopt($ch, CURLOPT_RANGE, $have . '-' . ($size - 1));
        curl_setopt($ch, CURLOPT_WRITEFUNCTION, static function ($ch, string $data) use ($fh, $have, &$restart): int {
            $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
            if ($code >= 300 && $code < 400) {
                return strlen($data);
            }
            if ($code !== 206 && !($code === 200 && $have === 0)) {
                $restart = $code === 200;
                return 0;
            }
            return (int) fwrite($fh, $data);
        });
        curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        $errno = curl_errno($ch);
        curl_close($ch);
        fclose($fh);
        clearstatcache(true, $dest);
        if ($restart) {
            unlink($dest);
            return false;
        }
        if ($errno === CURLE_OPERATION_TIMEDOUT) {
            return false;
        }
        if (($errno !== 0 && $errno !== CURLE_WRITE_ERROR) || ($code !== 206 && $code !== 200)) {
            throw new OcrImportError("download of $url failed: HTTP $code, curl $errno");
        }
        return (int) filesize($dest) === $size;
    }

    private function timeLeft(): float
    {
        return $this->deadline - microtime(true);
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
        $line = gmdate('Y-m-d H:i:s') . ' [auto-ocr] ' . $msg . PHP_EOL;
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

$opts = getopt('', ['config:', 'status', 'force', 'allow-drop', 'index-url:', 'db:', 'work-dir:', 'budget:', 'help']);
if (isset($opts['help'])) {
    echo "php import-ocr.php --config=FILE [--status] [--force] [--allow-drop]\n";
    exit(0);
}
$cfg = [
    'ocr_index_url' => '',
    'ocr_db_path' => '',
    'ocr_work_dir' => '',
    'work_dir' => '',
    'log_file' => '',
    'time_budget' => 240,
    'ocr_min_ratio' => 0.5,
    'ocr_max_bytes' => 3 * 1024 * 1024 * 1024,
    'allow_http' => false,
    'user_agent' => 'Tellidar-OCR-Import/' . OCR_IMPORTER_VERSION . ' (+https://tellidar.com)',
];
if (!isset($opts['config']) && is_file(__DIR__ . '/import-config.php')) {
    $opts['config'] = __DIR__ . '/import-config.php';
}
if (isset($opts['config'])) {
    $user = is_file((string) $opts['config']) ? require (string) $opts['config'] : null;
    if (!is_array($user)) {
        fwrite(STDERR, "config file {$opts['config']} not found or does not return an array\n");
        exit(1);
    }
    $cfg = array_merge($cfg, $user);
}
foreach (['index-url' => 'ocr_index_url', 'db' => 'ocr_db_path', 'work-dir' => 'ocr_work_dir', 'budget' => 'time_budget'] as $flag => $key) {
    if (isset($opts[$flag])) {
        $cfg[$key] = $key === 'time_budget' ? (int) $opts[$flag] : (string) $opts[$flag];
    }
}
if ($cfg['ocr_work_dir'] === '') {
    $cfg['ocr_work_dir'] = $cfg['work_dir'] !== '' ? rtrim($cfg['work_dir'], '/') . '/ocr' : ($cfg['ocr_db_path'] !== '' ? dirname($cfg['ocr_db_path']) . '/mirror-work/ocr' : '');
}
if ($cfg['log_file'] !== '') {
    $cfg['log_file'] = preg_replace('/mirror-import\.log$/', 'auto-ocr-import.log', $cfg['log_file']);
}
foreach (['ocr_index_url', 'ocr_db_path', 'ocr_work_dir'] as $k) {
    if ($cfg[$k] === '') {
        fwrite(STDERR, "missing setting: $k (see import-config.sample.php)\n");
        exit(1);
    }
}
$cfg['time_budget'] = max(30, min(290, (int) $cfg['time_budget']));
@set_time_limit((int) $cfg['time_budget'] + 50);
ini_set('memory_limit', '256M');

exit((new OcrImporter($cfg, $opts))->run());
