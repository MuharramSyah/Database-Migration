import os

import structlog
from typing import List, Optional, Dict
from sqlalchemy import text
from tools.database.base import SQL
from tools.models.procedure import ProcedureDefinitionModel, ConversionResult, MigrationBatch
from tools.models.table import (
    TableDefinitionModel, TableConversionResult, TableMigrationBatch
)

logger = structlog.get_logger(__name__)

class PostgreSQL(SQL):
    def __init__(self, dsn: str):
        super().__init__()
        self.engine = dsn

    def list_schema(self) -> List[str]:
        query = "SELECT schema_name FROM information_schema.schemata ORDER BY schema_name;"
        with self.engine.connect() as conn:
            result = conn.execute(query).mappings().all()
            return [row['schema_name'] for row in result]

    def list_tables(self, schema: Optional[str]) -> List[str]:
        query = """
            SELECT table_schema, table_name
            FROM information_schema.tables
            WHERE table_type = 'BASE TABLE'
              AND table_schema NOT IN ('pg_catalog', 'information_schema')
            ORDER BY table_schema, table_name;
        """
        with self.engine.connect() as conn:
            result = conn.execute(query).mappings().all()
            return [row['schema_name'] for row in result]

    def list_procedure(self, schema: Optional[str]) -> List[ProcedureDefinitionModel]:
        query = """
            SELECT 
                p.proname AS procedure_name,
                n.nspname AS ROUTINE_SCHEMA,
                pg_get_functiondef(p.oid) AS ROUTINE_DEFINITION
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE p.prokind = 'f'  -- 'f' = function
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                {f"AND n.nspname = {schema}" if schema else ""}
            ORDER BY n.nspname, p.proname;
        """
        with self.engine.connect() as conn:
            result = conn.execute(query).mappings().all()
            return [ProcedureDefinitionModel(**row) for row in result]

    def create_schema(self, schema: str):
        if not schema.isidentifier():
            raise ValueError("Invalid schema name")

        query = f'CREATE SCHEMA IF NOT EXISTS "{schema}";'
        with self.engine.connect() as conn:
            try:
                conn.execute(query)
                conn.commit()
            except Exception as e:
                logger.error("Failed to create schema", error=str(e))
                raise

    @staticmethod
    def write_sql(sql: str, function_name: str, directory:str="temp"):
        with open(os.path.join(directory, function_name + ".sql"), "w") as file:
            file.write(sql)

    def deploy_converted_procedures(self, migration_batch: MigrationBatch, 
                                  target_schema: Optional[str] = None,
                                  validate_syntax: bool = True) -> Dict[str, any]:
        """
        Deploy converted procedures to PostgreSQL
        :param migration_batch: Batch of converted procedures
        :param target_schema: Target schema for deployment (optional)
        :param validate_syntax: Whether to validate syntax before deployment
        :return: Deployment results
        """
        deployment_results = {
            'successful_deployments': [],
            'failed_deployments': [],
            'warnings': [],
            'deployment_summary': {}
        }
        
        successful_count = 0
        failed_count = 0
        
        for conversion_result in migration_batch.procedures:
            procedure_name = conversion_result.original_procedure.procedure_name
            self.write_sql(sql=conversion_result.original_procedure.ROUTINE_DEFINITION,
                           function_name=conversion_result.original_procedure.procedure_name,
                           directory="temp/original")

            # Skip failed conversions
            if not conversion_result.conversion_success:
                failed_count += 1
                deployment_results['failed_deployments'].append({
                    'procedure_name': procedure_name,
                    'reason': 'Conversion failed',
                    'error': 'Conversion was not successful'
                })
                continue

            # Prepare the function code
            function_code = self._clean_function_code(conversion_result.converted_code)
            
            # Add schema prefix if specified
            if target_schema:
                # Simple schema injection - would need more sophisticated parsing for production
                if 'CREATE OR REPLACE FUNCTION' in function_code.upper():
                    function_code = function_code.replace(
                        'CREATE OR REPLACE FUNCTION',
                        f'CREATE OR REPLACE FUNCTION "{target_schema}".',
                        1
                    )
            
            # Ensure function names are properly quoted to preserve case
            function_code = self._ensure_function_name_quoted(function_code, procedure_name)

            # Attempt deployment
            try:
                with self.engine.connect() as conn:
                    # Begin transaction
                    trans = conn.begin()
                    try:
                        # Execute the function creation
                        conn.execute(text(function_code))
                        trans.commit()
                        
                        successful_count += 1
                        deployment_results['successful_deployments'].append({
                            'procedure_name': procedure_name,
                            'schema': target_schema or conversion_result.original_procedure.ROUTINE_SCHEMA,
                            'warnings': conversion_result.warnings
                        })
                        self.write_sql(sql=conversion_result.converted_code,
                                       function_name=conversion_result.original_procedure.procedure_name,
                                       directory="temp/success")
                        
                        logger.info("Successfully deployed function", 
                                  function_name=procedure_name, 
                                  schema=target_schema)
                        
                    except Exception as deploy_error:
                        trans.rollback()
                        self.write_sql(sql=conversion_result.converted_code,
                                       function_name=conversion_result.original_procedure.procedure_name,
                                       directory="temp/failed")
                        raise deploy_error
                        
            except Exception as e:
                failed_count += 1
                error_msg = str(e)
                deployment_results['failed_deployments'].append({
                    'procedure_name': procedure_name,
                    'reason': 'Deployment failed',
                    'error': error_msg
                })
                
                logger.error("Failed to deploy function", 
                           function_name=procedure_name, 
                           error=error_msg)
        
        # Summary
        deployment_results['deployment_summary'] = {
            'total_procedures': len(migration_batch.procedures),
            'successful_deployments': successful_count,
            'failed_deployments': failed_count,
            'success_rate': f"{(successful_count/len(migration_batch.procedures)*100):.1f}%" if migration_batch.procedures else "0%",
            'batch_id': migration_batch.batch_id
        }
        
        return deployment_results

    def validate_function_syntax(self, function_code: str) -> Dict[str, any]:
        """
        Validate PostgreSQL function syntax without creating the function
        :param function_code: Function code to validate
        :return: Validation results
        """
        validation_result = {
            'is_valid': False,
            'error_message': None,
            'suggestions': []
        }
        
        try:
            # Clean the function code first
            cleaned_code = self._clean_function_code(function_code)
            
            # Use a transaction that we'll rollback to test syntax
            with self.engine.connect() as conn:
                trans = conn.begin()
                try:
                    # Try to execute the function creation
                    conn.execute(text(cleaned_code))
                    validation_result['is_valid'] = True
                    # Always rollback - we're just testing syntax
                    trans.rollback()
                except Exception as e:
                    validation_result['error_message'] = str(e)
                    validation_result['suggestions'] = self._analyze_sql_error(str(e))
                    trans.rollback()
        except Exception as e:
            validation_result['error_message'] = f"Connection error: {str(e)}"
        
        return validation_result

    def _analyze_sql_error(self, error_message: str) -> List[str]:
        """
        Analyze PostgreSQL error message and provide suggestions
        :param error_message: Error message from PostgreSQL
        :return: List of suggestions
        """
        suggestions = []
        error_lower = error_message.lower()
        
        if 'syntax error' in error_lower:
            suggestions.append("Check for missing semicolons or incorrect SQL syntax")
        
        if 'function' in error_lower and 'does not exist' in error_lower:
            suggestions.append("Verify function names and ensure dependent functions exist")
        
        if 'type' in error_lower and 'does not exist' in error_lower:
            suggestions.append("Check data type mappings - some SQL Server types may not exist in PostgreSQL")
        
        if 'column' in error_lower and 'does not exist' in error_lower:
            suggestions.append("Verify table structure and column names match PostgreSQL schema")
        
        if '@' in error_message:
            suggestions.append("Remove @ symbols - PostgreSQL doesn't use @ for variable names")
        
        if 'begin' in error_lower and 'transaction' in error_lower:
            suggestions.append("Use 'BEGIN;' instead of 'BEGIN TRANSACTION' in PostgreSQL")
        
        if 'cross-database references are not implemented' in error_lower:
            suggestions.append("Remove database prefixes from table/function names (database.schema.table -> schema.table)")
            suggestions.append("Use schema-qualified names instead of cross-database references")
            suggestions.append("Consider consolidating objects into the same database")
        
        if 'relation' in error_lower and 'does not exist' in error_lower:
            suggestions.append("Verify that all referenced tables exist in the target PostgreSQL database")
            suggestions.append("Check if table names were properly converted from SQL Server naming conventions")
        
        if 'operator does not exist' in error_lower:
            suggestions.append("Check data type compatibility - PostgreSQL may require explicit type casting")
            suggestions.append("Review function calls and operators that may differ between SQL Server and PostgreSQL")
        
        return suggestions

    def _clean_function_code(self, function_code: str) -> str:
        """
        Clean function code by removing markdown formatting and validation warnings
        :param function_code: Raw function code that may contain markdown or comments
        :return: Cleaned function code ready for execution
        """
        import re
        
        if not function_code:
            return function_code
            
        # Split into lines for processing
        lines = function_code.split('\n')
        cleaned_lines = []
        in_sql_block = False
        skip_line = False
        
        for line in lines:
            # Skip validation warning comments
            if line.strip().startswith('-- VALIDATION WARNINGS:'):
                skip_line = True
                continue
            elif line.strip().startswith('-- WARNING:') or line.strip().startswith('-- ERROR:'):
                continue
            elif skip_line and line.strip().startswith('--'):
                continue
            # Skip standalone database type identifiers that shouldn't be in the SQL
            elif line.strip().lower() in ['postgresql', 'plpgsql', 'postgres', 'sql server', 'sqlserver', 'mysql', 'oracle']:
                continue
            # Skip lines that only contain database type identifiers (case variations)
            elif re.match(r'^\s*(postgresql|plpgsql|postgres|sql\s+server|sqlserver|mysql|oracle)\s*$', line, re.IGNORECASE):
                continue
            else:
                skip_line = False
            
            # Handle markdown code blocks
            if line.strip() == '```sql' or line.strip() == '```':
                if line.strip() == '```sql':
                    in_sql_block = True
                else:
                    in_sql_block = False
                continue
            
            # Skip lines outside SQL blocks if we're in markdown mode
            if '```' in function_code and not in_sql_block and not line.strip().startswith('CREATE'):
                # Check if this is the start of actual SQL
                if any(keyword in line.upper() for keyword in ['CREATE', 'ALTER', 'DROP', 'SELECT', 'INSERT', 'UPDATE', 'DELETE']):
                    in_sql_block = True
                else:
                    continue
            
            cleaned_lines.append(line)
        
        cleaned_code = '\n'.join(cleaned_lines)
        
        # Remove any remaining markdown artifacts
        cleaned_code = cleaned_code.replace('```sql', '').replace('```', '')
        
        # Clean up cross-database references and other PostgreSQL incompatibilities
        cleaned_code = self._fix_postgresql_incompatibilities(cleaned_code)
        
        # Remove excessive whitespace but preserve SQL formatting
        lines = cleaned_code.split('\n')
        final_lines = []
        for line in lines:
            if line.strip() or (final_lines and final_lines[-1].strip()):
                final_lines.append(line)
        
        return '\n'.join(final_lines).strip()

    def _fix_postgresql_incompatibilities(self, code: str) -> str:
        """
        Fix common PostgreSQL incompatibilities in converted code
        :param code: SQL code that may contain incompatibilities
        :return: PostgreSQL-compatible code
        """
        import re
        
        # Fix cross-database references (database.schema.table -> "schema"."table")
        # Pattern: [database_name].[schema].[table] or database.schema.table
        code = re.sub(r'\[([^\]]+)\]\.\[([^\]]+)\]\.\[([^\]]+)\]', r'"\2"."\3"', code)
        code = re.sub(r'\[([^\]]+)\]\.([a-zA-Z_][a-zA-Z0-9_]*)\.\[([^\]]+)\]', r'"\2"."\3"', code)
        code = re.sub(r'([a-zA-Z_][a-zA-Z0-9_]*)\.[a-zA-Z_][a-zA-Z0-9_]*\.([a-zA-Z_][a-zA-Z0-9_]*)', r'"\2"', code)
        
        # Fix two-part names (schema.table -> "schema"."table")
        code = re.sub(r'([a-zA-Z_][a-zA-Z0-9_]*\s*)\.\s*([a-zA-Z_][a-zA-Z0-9_]*)', r'"\1"."\2"', code)
        
        # Remove square brackets from identifiers and replace with double quotes (SQL Server style)
        code = re.sub(r'\[([^\]]+)\]', r'"\1"', code)
        
        # Fix common SQL Server functions
        replacements = {
            'GETDATE()': 'NOW()',
            'GETUTCDATE()': 'NOW() AT TIME ZONE \'UTC\'',
            'ISNULL(': 'COALESCE(',
            'LEN(': 'LENGTH(',
            'DATEDIFF(': 'EXTRACT(EPOCH FROM (',  # Simplified - would need more complex logic
            'CHARINDEX(': 'POSITION(',
            '@@ROWCOUNT': 'ROW_COUNT()',
            '@@ERROR': '0',  # PostgreSQL doesn't have direct equivalent
            'RAISERROR': 'RAISE EXCEPTION',
            'BEGIN TRAN': 'BEGIN',
            'COMMIT TRAN': 'COMMIT',
            'ROLLBACK TRAN': 'ROLLBACK'
        }
        
        for old, new in replacements.items():
            code = code.replace(old, new)
        
        # Fix data types
        type_replacements = {
            'VARCHAR(MAX)': 'TEXT',
            'NVARCHAR(MAX)': 'TEXT',
            'DATETIME': 'TIMESTAMP',
            'DATETIME2': 'TIMESTAMP',
            'SMALLDATETIME': 'TIMESTAMP',
            'MONEY': 'DECIMAL(19,4)',
            'SMALLMONEY': 'DECIMAL(10,4)',
            'UNIQUEIDENTIFIER': 'UUID',
            'BIT': 'BOOLEAN',
            'TINYINT': 'SMALLINT',
            'IMAGE': 'BYTEA',
            'VARBINARY(MAX)': 'BYTEA',
            'SYSNAME': 'VARCHAR(128)'
        }
        
        for old_type, new_type in type_replacements.items():
            code = re.sub(r'\b' + re.escape(old_type) + r'\b', new_type, code, flags=re.IGNORECASE)
        
        # Remove T-SQL specific syntax
        # Remove NOCOUNT setting
        code = re.sub(r'SET\s+NOCOUNT\s+(ON|OFF)\s*;?', '', code, flags=re.IGNORECASE)
        
        # Convert output parameters syntax (simplified)
        code = re.sub(r'@(\w+)\s+OUTPUT', r'INOUT \1', code, flags=re.IGNORECASE)
        
        # Fix variable declarations
        code = re.sub(r'DECLARE\s+@(\w+)', r'DECLARE \1', code, flags=re.IGNORECASE)
        
        # Remove @ symbols from variable names
        code = re.sub(r'@(\w+)', r'\1', code)
        
        # Fix temporary table syntax
        code = re.sub(r'#(\w+)', r'temp_\1', code)
        
        return code

    def _ensure_function_name_quoted(self, function_code: str, procedure_name: str) -> str:
        """
        Ensure function name is properly quoted to preserve case sensitivity
        :param function_code: The function code
        :param procedure_name: The original procedure name
        :return: Function code with properly quoted function name
        """
        import re
        
        # Pattern to find CREATE OR REPLACE FUNCTION with schema and function name
        # This handles: CREATE OR REPLACE FUNCTION "schema"."function_name" or "schema".function_name
        pattern = r'(CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+)(?:"([^"]+)")\.(?:"?([^"(]+)"?\s*\()'
        
        def replace_function_name(match):
            prefix = match.group(1)  # CREATE OR REPLACE FUNCTION
            schema = match.group(2)  # schema name (already quoted)
            function_name = match.group(3)  # function name (might not be quoted)
            
            # Always ensure the function name is quoted to preserve case
            return f'{prefix}"{schema}"."{function_name}"('
        
        # Replace the function definition
        function_code = re.sub(pattern, replace_function_name, function_code)
        
        # Also handle case where there's no schema prefix
        # Pattern: CREATE OR REPLACE FUNCTION function_name(
        pattern_no_schema = r'(CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+)([^"(\s]+)\s*\('
        
        def replace_function_name_no_schema(match):
            prefix = match.group(1)  # CREATE OR REPLACE FUNCTION
            function_name = match.group(2)  # function name
            
            # Always ensure the function name is quoted to preserve case
            return f'{prefix}"{function_name}"('
        
        # Replace function definition without schema
        function_code = re.sub(pattern_no_schema, replace_function_name_no_schema, function_code)
        
        return function_code

    def get_function_performance_stats(self, function_name: str, schema: Optional[str] = None) -> Dict:
        """
        Get performance statistics for a deployed function
        :param function_name: Name of the function
        :param schema: Optional schema name
        :return: Performance statistics
        """
        # Query pg_stat_user_functions for function statistics
        stats_query = """
        SELECT 
            schemaname,
            funcname,
            calls,
            total_time,
            self_time,
            (total_time / NULLIF(calls, 0))::numeric(10,2) as avg_time
        FROM pg_stat_user_functions 
        WHERE funcname = :function_name
        """
        
        if schema:
            stats_query += " AND schemaname = :schema"
        
        try:
            with self.engine.connect() as conn:
                if schema:
                    result = conn.execute(text(stats_query), 
                                        {"function_name": function_name, "schema": schema}).mappings().first()
                else:
                    result = conn.execute(text(stats_query), 
                                        {"function_name": function_name}).mappings().first()
                
                if result:
                    return dict(result)
                else:
                    return {"message": "No statistics available - function may not have been called yet"}
                    
        except Exception as e:
            logger.error("Failed to get function performance stats", 
                       function_name=function_name, error=str(e))
            return {"error": str(e)}

    def execute_function(self, function_name: str, parameters: List = None, schema: Optional[str] = None) -> Dict:
        """
        Execute a PostgreSQL function with optional parameters
        :param function_name: Name of the function to execute
        :param parameters: List of parameters to pass to the function
        :param schema: Optional schema name
        :return: Execution results
        """
        if parameters is None:
            parameters = []
        
        # Build the function call with proper PostgreSQL schema quoting
        schema_prefix = f'"{schema}".' if schema else ""
        param_placeholders = ", ".join([f":{i+1}" for i in range(len(parameters))])
        function_call = f"SELECT {schema_prefix}{function_name}({param_placeholders})"
        
        execution_result = {
            'success': False,
            'result': None,
            'error': None,
            'execution_time': None
        }
        
        try:
            import time
            start_time = time.time()
            
            with self.engine.connect() as conn:
                # Create parameter dictionary for SQLAlchemy
                param_dict = {str(i+1): param for i, param in enumerate(parameters)}
                print(function_call)
                result = conn.execute(text(function_call), param_dict)
                execution_result['result'] = [dict(row) for row in result.mappings()]
                execution_result['success'] = True
                execution_result['execution_time'] = f"{(time.time() - start_time):.3f}s"
                
                logger.info("Successfully executed function", 
                          function_name=function_name, 
                          execution_time=execution_result['execution_time'])
                
        except Exception as e:
            execution_result['error'] = str(e)
            logger.error("Failed to execute function", 
                       function_name=function_name, 
                       error=str(e))
        
        return execution_result

    def test_converted_function(self, conversion_result: ConversionResult, 
                              test_parameters: List = None, 
                              target_schema: Optional[str] = None) -> Dict:
        """
        Test a converted function by deploying and executing it
        :param conversion_result: Result from the conversion process
        :param test_parameters: Parameters to test the function with
        :param target_schema: Schema to deploy to
        :return: Test results
        """
        if test_parameters is None:
            test_parameters = []
            
        test_result = {
            'deployment_success': False,
            'execution_success': False,
            'validation_success': False,
            'deployment_error': None,
            'execution_error': None,
            'execution_result': None,
            'performance_stats': None
        }
        
        function_name = conversion_result.original_procedure.procedure_name
        
        try:
            # Step 1: Validate syntax
            validation = self.validate_function_syntax(conversion_result.converted_code)
            test_result['validation_success'] = validation['is_valid']


            if not validation['is_valid']:
                test_result['deployment_error'] = f"Validation failed: {validation['error_message']}"
                return test_result
            
            # Step 2: Deploy the function
            # Create a mock migration batch for deployment
            from tools.models.procedure import MigrationBatch
            mock_batch = MigrationBatch(
                batch_id="test_batch",
                procedures=[conversion_result]
            )
            
            deployment_results = self.deploy_converted_procedures(mock_batch)
            
            if deployment_results['successful_deployments']:
                test_result['deployment_success'] = True
                
                # Step 3: Execute the function
                execution_result = self.execute_function(
                    function_name, 
                    test_parameters, 
                    target_schema
                )
                
                test_result['execution_success'] = execution_result['success']
                test_result['execution_result'] = execution_result['result']
                test_result['execution_error'] = execution_result['error']
                
                # Step 4: Get performance stats
                if execution_result['success']:
                    test_result['performance_stats'] = self.get_function_performance_stats(
                        function_name, target_schema
                    )
                    
            else:
                test_result['deployment_error'] = deployment_results['failed_deployments'][0]['error']
                
        except Exception as e:
            test_result['deployment_error'] = str(e)
            logger.error("Test failed", function_name=function_name, error=str(e))
        
        return test_result

    def execute_sql(self, sql_query: str, parameters: Dict = None) -> Dict:
        """
        Execute arbitrary SQL query on PostgreSQL
        :param sql_query: SQL query to execute
        :param parameters: Optional parameters for the query
        :return: Execution results
        """
        if parameters is None:
            parameters = {}
            
        execution_result = {
            'success': False,
            'result': None,
            'error': None,
            'row_count': 0
        }
        
        try:
            with self.engine.connect() as conn:
                result = conn.execute(text(sql_query), parameters)
                
                # Handle different types of queries
                if result.returns_rows:
                    rows = [dict(row) for row in result.mappings()]
                    execution_result['result'] = rows
                    execution_result['row_count'] = len(rows)
                else:
                    execution_result['row_count'] = result.rowcount
                    execution_result['result'] = f"Query executed successfully. Rows affected: {result.rowcount}"
                
                execution_result['success'] = True
                conn.commit()
                
        except Exception as e:
            execution_result['error'] = str(e)
            logger.error("SQL execution failed", query=sql_query[:100], error=str(e))
        
        return execution_result

    def deploy_converted_tables(self, migration_batch: TableMigrationBatch, 
                               target_schema: Optional[str] = None,
                               create_schema_if_not_exists: bool = True) -> Dict[str, any]:
        """
        Deploy converted tables to PostgreSQL
        :param migration_batch: Batch of converted tables
        :param target_schema: Target schema for deployment (optional)
        :param create_schema_if_not_exists: Whether to create schema if it doesn't exist
        :return: Deployment results
        """
        deployment_results = {
            'successful_deployments': [],
            'failed_deployments': [],
            'warnings': [],
            'deployment_summary': {}
        }
        
        successful_count = 0
        failed_count = 0
        
        # Create target schema if specified and doesn't exist
        if target_schema and create_schema_if_not_exists:
            try:
                self.create_schema(target_schema)
                logger.info("Target schema ensured", schema=target_schema)
            except Exception as e:
                logger.warning("Could not ensure target schema", schema=target_schema, error=str(e))
        
        for conversion_result in migration_batch.tables:
            table_name = conversion_result.original_table.table_name
            schema_name = target_schema or conversion_result.original_table.schema_name
            
            # Skip failed conversions
            if not conversion_result.conversion_success:
                failed_count += 1
                deployment_results['failed_deployments'].append({
                    'table_name': table_name,
                    'schema': schema_name,
                    'reason': 'Conversion failed',
                    'error': 'Conversion was not successful'
                })
                continue
            
            # Prepare the DDL
            ddl = conversion_result.converted_ddl
            
            # Add schema prefix if specified
            if target_schema:
                # Simple schema injection for table creation
                if 'CREATE TABLE' in ddl.upper():
                    ddl = ddl.replace(
                        'CREATE TABLE',
                        f'CREATE TABLE "{target_schema}".',
                        1
                    )
            
            # Attempt deployment
            try:
                with self.engine.connect() as conn:
                    # Begin transaction
                    trans = conn.begin()
                    try:
                        # Split DDL into statements and execute each
                        statements = self._split_ddl_statements(ddl)
                        
                        for statement in statements:
                            if statement.strip():
                                conn.execute(text(statement))
                        
                        trans.commit()
                        
                        successful_count += 1
                        deployment_results['successful_deployments'].append({
                            'table_name': table_name,
                            'schema': schema_name,
                            'warnings': conversion_result.warnings,
                            'data_type_mappings': conversion_result.data_type_mappings
                        })
                        
                        logger.info("Successfully deployed table", 
                                  table_name=table_name, 
                                  schema=schema_name)
                        
                    except Exception as deploy_error:
                        trans.rollback()
                        raise deploy_error
                        
            except Exception as e:
                failed_count += 1
                error_msg = str(e)
                deployment_results['failed_deployments'].append({
                    'table_name': table_name,
                    'schema': schema_name,
                    'reason': 'Deployment failed',
                    'error': error_msg
                })
                
                logger.error("Failed to deploy table", 
                           table_name=table_name, 
                           error=error_msg)
        
        # Summary
        deployment_results['deployment_summary'] = {
            'total_tables': len(migration_batch.tables),
            'successful_deployments': successful_count,
            'failed_deployments': failed_count,
            'success_rate': f"{(successful_count/len(migration_batch.tables)*100):.1f}%" if migration_batch.tables else "0%",
            'batch_id': migration_batch.batch_id
        }
        
        return deployment_results

    def _split_ddl_statements(self, ddl: str) -> List[str]:
        """
        Split DDL into individual statements for execution
        :param ddl: Complete DDL string
        :return: List of individual SQL statements
        """
        # Simple statement splitting - could be made more sophisticated
        statements = []
        
        # Split by semicolons, but be careful with function bodies, etc.
        parts = ddl.split(';')
        current_statement = ""
        
        for part in parts:
            current_statement += part
            
            # Check if this looks like a complete statement
            # This is a simplified approach - for production, would need proper SQL parsing
            if (current_statement.strip() and 
                not current_statement.strip().startswith('--') and
                ('CREATE' in current_statement.upper() or 
                 'ALTER' in current_statement.upper() or
                 'INSERT' in current_statement.upper())):
                statements.append(current_statement.strip() + ';')
                current_statement = ""
            else:
                current_statement += ';'
        
        # Add any remaining statement
        if current_statement.strip() and current_statement.strip() != ';':
            statements.append(current_statement.strip())
        
        return [stmt for stmt in statements if stmt.strip() and stmt.strip() != ';']

    def validate_table_ddl(self, ddl: str) -> Dict[str, any]:
        """
        Validate PostgreSQL table DDL syntax without creating the table
        :param ddl: Table DDL to validate
        :return: Validation results
        """
        validation_result = {
            'is_valid': False,
            'error_message': None,
            'suggestions': []
        }
        
        try:
            # Use a transaction that we'll rollback to test syntax
            with self.engine.connect() as conn:
                trans = conn.begin()
                try:
                    # Split DDL and try to execute each statement
                    statements = self._split_ddl_statements(ddl)
                    
                    for statement in statements:
                        if statement.strip():
                            conn.execute(text(statement))
                    
                    validation_result['is_valid'] = True
                    # Always rollback - we're just testing syntax
                    trans.rollback()
                    
                except Exception as e:
                    validation_result['error_message'] = str(e)
                    validation_result['suggestions'] = self._analyze_sql_error(str(e))
                    trans.rollback()
                    
        except Exception as e:
            validation_result['error_message'] = f"Connection error: {str(e)}"
        
        return validation_result

    @staticmethod
    def write_table_sql(ddl: str, table_name: str, schema: str = None):
        """Write table DDL to a SQL file"""
        filename = f"{schema}_{table_name}" if schema else table_name
        with open(os.path.join("temp", f"{filename}_table.sql"), "w") as file:
            file.write(ddl)